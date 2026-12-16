# vadgr-skill

An agent skill that turns a machine into a build host for the vadgr products. A host runs the
work of an iteration with the other hosts: it implements an item, proves it on its own
platform, hands what other platforms owe to the hosts that run them, and keeps its state in
a ledger on disk, so a power cut or a lost machine costs no work.

The skill runs under an agent CLI. `SKILL.md` is what the agent reads; the scripts it names
decide every step, and the agent does the work between them.

`bootstrap.md` has the one line that starts setup on a new machine.

## Layout

| folder | what it holds |
|---|---|
| `commands/` | the commands a person types: setup, status, network, auto-implement, resume, stop, halt, retry, level, retire |
| `supervisor/` | the supervisor that keeps the agent sessions running, the steps of one tick, and the host's reading of the oracle |
| `ledger/` | the ledger, its write procedure and the conductor lease |
| `gates/` | the gates a work item passes before it moves on |
| `obligations/` | what each platform owes for a change, and the handoff between hosts |
| `fleet/` | the hosts' heartbeats, verdicts, takeover and retirement |
| `effects/` | the only way a session makes an effect outside the machine, and its hook |
| `phone/` | the arbiter of the shared test phone |
| `oracle/` | the defect oracle and the brake, computed only from the answers of git and GitHub that it is given |
| `verify/` | the workflow enumerator; the closure of the files a set one job runs, with its code owners check; the readers of the documents and runbooks; the comparison of a pull request's base and head, what the head loses and who decides each finding; and the readers a host shares with a verifying job: the ledger's records and the work item, the control files and the owner's records, the owner's mode, and the rules of the cells; and `api.py`, the one way a set one job reaches GitHub's API |
| `owner/` | the commands the owner runs on a device of their own |
| `revival/` | the boot and revival units, and the fixed launcher |
| `scripts/` | the style check that the style gate runs, and the credential and attribution scans |
| `tests/` | the unit tests, and the live drivers (`e2e_*.py`) |

## Tests

The standard library of Python 3.12 is all the code needs:

```
python -m unittest discover -s tests -t .
```

CI runs the same suite in shards on the slower runners: `python -m tests.shard K/N` runs
shard K of N, and every module is in exactly one shard. The shards take the modules by their time,
as `tests/shard_times.json` gives it, so the jobs of one system end close together.

The live drivers in `tests/e2e_*.py` run against real machines and real repositories, and need
the setup that each one names in its first lines.
