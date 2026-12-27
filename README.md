# Fleet Service

A backend for generic connected devices: it takes in telemetry, keeps each device's current state and delivers commands.

So far:

- **A customer** can register a device, list the devices they have, read one's state, name one, take one's name away, replace one's credential, remove one, send one a command, read a command's status and take back a command the device hasn't taken.
- **A device** can send telemetry, read the commands waiting for it and acknowledge one it has taken.

Every request except the health check needs a secret, sent as `Authorization: Bearer <secret>`: the customer's API key, or the device's own credential.

| Request | Secret | Result |
|---|---|---|
| `GET /health` | None | Says the service is running: `200` and `{"status": "ok"}`. It takes no secret and answers the same with an invalid one, and it reads nothing, so it answers while the database or the queue is down too. |
| `POST /devices` | API key | Registers a device and returns its ID and its credential. The credential is never shown again. The body may name the device, `{"name": "Front door"}`, and the device and its name are stored in one write, so it has that name from the first read on. A name is text of 1 to 64 characters, and one that breaks the limits is refused with `422` and registers nothing. Without a body, or with one that carries no name, the device starts unnamed, and `PUT /devices/{device_id}/name` gives it one later. |
| `GET /devices` | API key | Lists the customer's devices, sorted by device ID. Only the IDs are in the list. It can be asked for a page with `limit`, from 1 to 100, and `after`, a device ID: the list then holds at most `limit` devices, starting with the first ID that sorts after `after`, and `next_after`, the last ID on the page, when more devices follow. |
| `GET /devices/{device_id}` | API key | Returns the device's state, with its `name` when the customer has given it one. `has_reported` is `false` until its first telemetry is processed. |
| `PUT /devices/{device_id}/name` | API key | Gives the device the name in the body, `{"name": "Front door"}`, and answers `204` with no body. A name is text of 1 to 64 characters, and naming it again replaces the name. |
| `DELETE /devices/{device_id}/name` | API key | Takes the device's name away and answers `204` with no body. The device's state then shows no name at all, like that of a device that was never named, and it can be named again. Everything else about it stays as it is: its readings, its message count and its credential. A device without a name answers `204` too, and is left as it is. Another customer's device, a missing one and a removed one are all refused with `404`, and nothing is written for any of them. |
| `POST /devices/{device_id}/credential` | API key | Gives the device a new credential and answers `201` with its ID and the credential, the same shape as `POST /devices`. The credential is only its hash in the database and is never shown again, and the old one stops working at once, so a device that goes on sending with it is refused like one with an invalid one. Nothing else about the device changes, and the telemetry it has already sent is still processed. Another customer's device and a missing one are both refused with `404`, and nothing is written for either. |
| `DELETE /devices/{device_id}` | API key | Removes the device and answers `204` with no body. The device leaves the list, reading its state is refused like that of a device that never existed, and its credential stops working. Telemetry still in the queue at the removal changes nothing. |
| `POST /devices/{device_id}/commands` | API key | Stores the command in the body, `{"name": "restart"}`, and answers `201` with its ID and `status: "pending"`. A command name is text of 1 to 64 characters, and the ID is the service's own, so sending one again is a new command. At most 100 commands may wait for one device, so a device that stays offline doesn't collect them without end: the 100th is accepted, and one more is refused with `409` and a reason, and nothing is stored for it. A command the device has taken no longer counts, so acknowledging one makes room for another. Every device has its own limit, and requests that arrive at the same moment may go over it by a few. |
| `GET /devices/{device_id}/commands/{command_id}` | API key | Returns the command's ID, its `name` and its `status`: `pending` until the device has taken it, and `acknowledged` from then on. Whether the command succeeded is not reported. Another customer's device, a missing or removed one, a command that isn't there and one of another device are all refused with the same `404`, and a command ID of over 64 characters with `422`. Reading it changes nothing, so the device still gets a command it hasn't taken. |
| `DELETE /devices/{device_id}/commands/{command_id}` | API key | Takes a pending command back and answers `204` with no body, so the device never gets it, and reading it is refused like that of a command that was never sent. The device's other commands stay as they were. A command the device has acknowledged can't be taken back: it answers `409` with the reason and the command stays acknowledged, which holds too when the device acknowledges it while the command is being taken back. Another customer's device, a missing or removed one, a command that isn't there, one already taken back and one of another device are all refused with the same `404`, and nothing is written for any of them. A command ID of over 64 characters is refused with `422`. |
| `GET /devices/{device_id}/commands` | Device credential | Returns the commands waiting for the device, oldest first: `{"commands": [{"command_id": "...", "name": "restart"}]}`. A device only ever sees its own. Reading them leaves them pending, so a device that never heard the answer can ask again and get the same commands. |
| `POST /devices/{device_id}/commands/{command_id}/acknowledgement` | Device credential | Records that the device has taken the command and answers `204` with no body. The device then no longer gets it from the list, and its other commands stay pending. Acknowledging it again answers `204` and changes nothing, so a device that never heard the answer can safely repeat it. A command that isn't there, and one of another device, are both refused with `404` and nothing is written, and a command ID of over 64 characters with `422`. Whether the command succeeded is not reported. |
| `POST /devices/{device_id}/telemetry` | Device credential | Queues a message and answers `202` once the queue has it. After a `5xx` answer, or none, the device can safely send the same message again, for up to 14 days. |
| `POST /devices/{device_id}/telemetry/batch` | Device credential | Queues 1 to 10 messages, `{"messages": [ ... ]}`, each shaped like the single message, and answers `202` once the queue has taken every one. If the queue didn't take them all, it answers with the same error as for a single message and the device sends the whole batch again: some may already be queued, and each message still counts once. A batch with no message, more than 10, or a malformed one is refused with `422`, and none of it is queued. |

A telemetry message looks like this:

```json
{
  "message_id": "3f0c",
  "sequence_number": 7,
  "timestamp": "2026-01-01T12:00:00Z",
  "readings": {"temperature": 20.5}
}
```

Anything else is refused with `422` and the reason, and is never queued. So are messages beyond these limits:

| Field | Limits |
|---|---|
| `message_id` | 1 to 128 characters |
| `sequence_number` | A whole number from 0 to 2^63 - 1 |
| `timestamp` | An ISO 8601 date and time with a time zone, not a number |
| `readings` | At most 100, each a finite number with a name of 1 to 64 characters |

Fields the service doesn't know are ignored, so that newer devices can send more.

A device gives every new message a new ID and a higher sequence number, and resends a message with both unchanged. Messages can then arrive twice, late or in any order:

- Each message counts once, as long as a device stops resending it 14 days after the first try.
- The state shows the readings with the highest sequence number. Arrival time and the device's clock play no part.

A message that can't be processed is tried 5 times, without holding up or repeating the others. It then moves to the `telemetry-dead-letters` queue for an operator to look at. SQS deletes it 14 days after the device sent it. A message that waits 7 days without being processed, because no consumer is running, is deleted too, so an outage must be fixed within that time.

## Development

You need [uv](https://docs.astral.sh/uv/) and [Node.js](https://nodejs.org/), which the type checker, Pyright, runs on. Tests run against [moto](https://docs.getmoto.org/), an in-process imitation of AWS, so no AWS account or credentials are needed.

```sh
make check                                  # every check
uv run pytest -k never_reported             # tests whose name matches
```

`make -j2 check` runs the same checks in parallel.

## PR Readiness

Every PR runs the same checks as `make check` and waits for its [Review](#review), then **PR Readiness** gives the single verdict. It is green only when every expected check ran and passed: a check that failed, was skipped, was cancelled or is missing makes it red.

`main` is protected by two GitHub rulesets:

- **Everyone, the owner included**, needs a PR that is up to date with `main` and has a green PR Readiness from GitHub Actions. Force pushes are refused, and nobody can bypass this.
- **Only the owner can update `main`**, and only by merging a PR. Otherwise anyone allowed to push a branch, such as a bot, could also merge.

### Changing an existing test

A PR that changes, deletes, renames or skips an existing test is red until the owner of this repo applies the label `test-change-approved`. The same goes for the helpers, fixtures and data in `tests/`. New tests need nothing. Only the owner's own label counts, and applying or removing it updates the verdict without a new commit.

**Every push cancels the approval.** The label counts only if the owner applied it after the PR's latest push, so it never approves tests that the owner hasn't had the chance to see. After a new push, including a merge of `main`, the owner must remove the label and apply it again. Reload the PR before applying it: a push that arrived while the page was open may not be on it, and the label would approve that push too. The time of the push comes from GitHub, not from the commit, whose date anyone can set. If GitHub doesn't give that time, the check is red.

The check compares code without running it, so it can miss an indirect way to switch a test off, such as a setting in `pyproject.toml`, a new `pytest.ini` or a new module that replaces an installed one.

### Changing the gates

A new check needs a target in the `Makefile`'s `check` list, a job in `.github/workflows/pr.yml`, a place in that workflow's `needs` list, and its name in `gates/pr_readiness.py`. The exception is `review-result`, which exists only on a PR and is only in the `needs` list.

A PR runs its own copy of the workflow, the gate and the checks' settings, so it could make itself green. Read any change to `.github/`, `gates/`, `Makefile` or `pyproject.toml` before merging it.

## Review

The Software Factory also reviews every PR by the owner or the factory: a model reads the change without running it, and its findings appear in one comment. A new push starts a new Review. The result is the commit status `Review`: passed, blocked, failed or not reviewed.

PR Readiness waits up to 25 minutes for the result on the PR's latest commit, and is red unless the Review passed. Its message says whether the Review found a problem, failed, didn't happen or is missing. After a PR is reopened or force-pushed, only a new result counts. The owner can also set the result by running the factory's `review` command by hand.

### Overruling a Review

The owner applies the label `review-overruled` and gives the reason in a comment. The label counts only if the owner applied it after the latest commit got its result. So after a new push, or when a Review ran again, remove it and apply it again. It doesn't replace a missing result.

### Running a failed Review again

PR Readiness doesn't notice a new result by itself, so this takes two steps. Both also work with the "Re-run" buttons on GitHub.

1. `gh run rerun <ID of the Review run>`, and wait until it is done.
2. `gh run rerun <ID of the PR run> --failed`. If that run was green, leave out `--failed`.

### Turning blocking off

If the reviewer misbehaves, open a PR that removes `review-result` from the `needs` list of `pr-readiness` in `.github/workflows/pr.yml`. A PR runs its own copy of that file, so a broken reviewer can't block this one. Reviews then only comment. Putting the name back turns blocking on again.

### Fix-ups

When the checks of a PR by the factory fail, the factory tries to repair it without being asked, up to three times. In each round, an agent gets the issue, the PR's code, what failed and what earlier rounds tried. The factory then adds one commit to the PR, posts a reply by the agent, or both. One comment on the PR lists every round with its result, its cost, its Trace ID and the size of the PR after it. It also says what happens next, or why the rounds stopped.

- **Your push ends it.** Once anyone but the factory has pushed to the PR, no Fix-up starts by itself. If you push while one is running, your commit stays and the Fix-up's result is discarded.
- **A round without a commit ends it too,** for example when its patch is refused, or when the agent only replies.
- **Nothing to repair:** no agent runs when `make check` passes in the factory's container. When only `test-change-approved` is missing, the comment says that the PR waits for it.
- **A Retrospective follows** when the rounds have stopped and the checks still fail. This comment says what each round tried, what still fails and why, but not what to do next: that is your decision. It costs about a cent on top of the limit. There is none when only the Review or your approval of changed tests keeps the PR red, or after your own push. If it failed, open the run that it came from and choose "Re-run failed jobs".
- **Limits:** three rounds and $0.25 for all of them together, and 500 changed lines for the whole PR. The agent may not touch workflows, gates, settings or dependencies.

### Ask for a Fix-up

To have a PR by the factory changed, comment on it as the owner:

```
/fix-up Also test a device that doesn't exist.
```

- **It also works on a green PR,** after the rounds have stopped, and after your own push. It hands the PR back to the factory until you push again.
- **Each request allows three new rounds and $0.25.** If the checks fail after the Fix-up, the next rounds use up what is left of that.
- **Only a new comment counts,** and only if it starts with `/fix-up`. Editing one starts nothing, and neither does a comment by anyone else.
- **A refused request gets a comment with the reason,** for example when the text is missing or the PR isn't by the factory.

### Who can start a Review or a Fix-up

Three policies under Settings → Actions → Policies control which events may start a workflow:

- **`review.yml`** starts only for `pull_request_target`, and only when the owner or the factory's App caused the event. GitHub refuses anyone else's PR before the job, which has secrets, can start. So that PR gets no Review and no result, and stays red. If the owner closes and reopens it, the job starts but only sets the result "not reviewed".
- **`fix-up.yml`** starts only for `workflow_run` and `issue_comment`, and only when the owner or the factory's App caused the event.
- **Every other workflow** starts only for `pull_request` and `issues`. A workflow that needs another event is blocked until the policy allows it.

GitHub always takes both workflows from `main`, so a PR that changes `review.yml` is still reviewed by the old version, and one that changes `fix-up.yml` is still repaired by the old one.
