# 0020: A Python client generated from the admin API

Status: accepted, 2026-12-24

## Context

Scripts, CI jobs and the command-line tool all call the admin API. A hand-written client drifts from the API one forgotten field at a time, and the drift shows only when somebody's script breaks. The API already describes itself in OpenAPI, because FastAPI builds the description from the same models that validate requests.

## Decision

### What is generated, and from what

- `scripts/generate_sdk.py` builds the admin API in memory and writes three files to `packages/sdk`: `openapi.json`, the description as the control plane serves it; `models.py`, its schemas as Pydantic models, by [datamodel-code-generator](https://github.com/koxudaxi/datamodel-code-generator); and `operations.py`, one method for each operation, by the script itself.
- A test runs the script with `--check` on both Python versions CI uses, and fails when any of the three files differs from what it would write. A change to the API is not finished until its client is regenerated and committed.
- The output depends only on the code: the generator is pinned exactly in the lock file, the timestamp is off, the target is Python 3.12, and the result is formatted with the repository's own ruff settings.
- The API names each operation after its handler (`list_teams`, `rotate_key`) and uses one schema for what is sent and what comes back, so the generated names read well.
- Errors are described as they are sent, `{"error": {"type", "message"}}`, in place of FastAPI's own shape for invalid requests.

### Where the generated models differ from the description

The generator works on a copy of the description; `openapi.json` stays exactly what the API serves.

- **Money** is never a float. Amounts are a `Money` from `tallygate.core`, read from strings, integers or `Decimal`, and sent as strings.
- **Secrets** that a request sends, such as a provider credential, are plain strings. As a `SecretStr`, they would be sent as `**********`.
- **Field names** are snake case in Python and camel case on the wire, by an alias generator on a shared base class. The script fails if any field would be sent under a name the API does not use.
- **Small schemas are inlined:** a name is a `str` with its pattern, not a class to wrap it in. Bounds on numbers in lists are left to the server.

### What is written by hand

- `AdminClient` signs in with an admin token, and adds `every()`, which follows `nextCursor` through every page of a list.
- A request sends only the fields the caller set. For a `PATCH`, the rest stays as it is. A `PUT` replaces a whole spec, so a field that is not set goes back to its default: to change one field, send the spec you read with that field changed. A method that changes a resource takes `if_match`, the version last read.
- Every answer that is not a success raises `AdminApiError`, with the status, the error's type and its message, also when the answer is not the API's own, such as a proxy's error page.
- Making a model with a misspelt field is an error, both for mypy and when the code runs. Reading an answer ignores fields the client does not know, so an older client can still read a newer API. It cannot keep them: a spec it reads and puts back loses the fields it does not know.

## Consequences

- The client is asynchronous only, on `httpx2`, which also lets tests run it against the API in the same process.
- Sessions, sign-in and password changes are for people in a browser, and are left out of the client.
- The generator and its dependencies are development dependencies only. The published client needs `httpx2`, `pydantic` and `tallygate-core`.
- A release of the generator that changes its output shows up as a stale client when it is upgraded, and is reviewed like any other change.
