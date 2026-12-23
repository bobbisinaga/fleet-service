# Fleet Service

A backend for generic connected devices: it takes in telemetry, keeps each device's current state and delivers commands.

So far a customer can register a device and read its state, and a device can send telemetry. Every request needs a secret, sent as `Authorization: Bearer <secret>`: the customer's API key, or the device's own credential.

| Request | Secret | Result |
|---|---|---|
| `POST /devices` | API key | Registers a device and returns its ID and its credential. The credential is never shown again. |
| `GET /devices/{device_id}` | API key | Returns the device's state. `has_reported` is `false` until its first telemetry is processed. |
| `POST /devices/{device_id}/telemetry` | Device credential | Queues a message and answers `202` once the queue has it. After any other answer, or none, the device can safely send the same message again, for up to 14 days. |

A telemetry message looks like this:

```json
{
  "message_id": "3f0c",
  "sequence_number": 7,
  "timestamp": "2026-01-01T12:00:00Z",
  "readings": {"temperature": 20.5}
}
```

A device gives every new message a new ID and a higher sequence number, and resends a message with both unchanged. Messages can then arrive twice, late or in any order:

- Each message counts once, as long as a device stops resending it 14 days after the first try.
- The state shows the readings with the highest sequence number. Arrival time and the device's clock play no part.

## Development

You need [uv](https://docs.astral.sh/uv/) and [Node.js](https://nodejs.org/), which the type checker, Pyright, runs on. Tests run against [moto](https://docs.getmoto.org/), an in-process imitation of AWS, so no AWS account or credentials are needed.

```sh
make check                                  # lint, types, and tests with coverage
uv run pytest -k never_reported             # tests whose name matches
```

`make -j2 check` runs the same checks in parallel.

## PR Readiness

Every PR runs the same checks as `make check`, then **PR Readiness** gives the single verdict. It is green only when every expected check ran and passed: a check that failed, was skipped, was cancelled or is missing makes it red.

A new check needs a target in the `Makefile`'s `check` list, a job in `.github/workflows/pr.yml`, a place in that workflow's `needs` list, and its name in `gates/pr_readiness.py`.

A PR runs its own copy of the workflow, the gate and the checks' settings, so it could make itself green. Read any change to `.github/`, `gates/`, `Makefile` or `pyproject.toml` before merging it.
