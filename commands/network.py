"""/vadgr network: the machines, the conductor and the phone, probed now, for a
phone screen. It changes nothing."""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commands import probes, screen  # noqa: E402
from commands.identity import os_hostname  # noqa: E402
from commands.machine_lock import host_platform  # noqa: E402
from commands.view import Halt  # noqa: E402
from fleet.gone import retired  # noqa: E402
from ledger.records import Lease  # noqa: E402
from phone.said import holder_words, newest  # noqa: E402

_PINGS_AT_ONCE = 8
_NOT_RUN = probes.Probe("not run", "")


@dataclass(frozen=True)
class HostState:
    host_id: str
    state: str          # answers, silent, not on tailnet, or not run
    age: tuple[int | None, bool]
    conductor: bool


@dataclass(frozen=True)
class MachineState:
    machine_id: str
    hosts: list[HostState]


@dataclass(frozen=True)
class Here:
    is_host: bool
    tailnet: probes.Probe
    github: probes.Probe
    agent: probes.Probe


@dataclass(frozen=True)
class Network:
    halt: Halt | None
    lease: Lease | None
    machines: list[MachineState] | None   # None with no valid host map
    here: Here | None = None
    phone_machine: str = ""
    phone: probes.Probe = _NOT_RUN
    foreign: tuple[str, ...] = ()
    holder: str = ""                       # from the bridge host's newest phone record
    retired: tuple[str, ...] = ()


def _state(run: probes.Run, tailnet: probes.Tailnet, hostname: str) -> tuple[str, str]:
    """The state, and the reason when the tool gives one."""
    if tailnet.here is None:
        return "not run", tailnet.probe.why
    if hostname == tailnet.here.name.lower():
        return "answers", ""
    nodes = [n for n in tailnet.peers if n.name.lower() == hostname]
    if not nodes:
        return "not on tailnet", ""
    # A WSL node carries its Windows machine's name, so any of them decides.
    why = ""
    for node in nodes:
        found = probes.answers(run, node)
        if found.result == "pass":
            return "answers", ""
        why = found.why
    return "silent", why


def _bridge_name(host_map: dict) -> str | None:
    """The bridge is the machine itself, never a guest on it: a guest has its
    own loopback. The machine's first row is not a guest."""
    return next((h["hostname"].lower() for h in host_map["hosts"] if h["machine_id"] == host_map["phone_bridge_machine"]), None)


def gather(view, run: probes.Run, phone_probe: Callable[[], probes.Probe]) -> Network:
    host_map, lease, now = view.host_map(), view.lease(), view.now()
    if host_map is None:
        return Network(view.halted(), lease, None)
    tailnet = probes.tailnet(run)
    rows = host_map["hosts"]
    names = sorted({h["hostname"].lower() for h in rows})
    with ThreadPoolExecutor(_PINGS_AT_ONCE) as pool:
        states = dict(zip(names, pool.map(lambda name: _state(run, tailnet, name)[0], names)))
    machines = [MachineState(m["machine_id"], [
        HostState(h["host_id"], states[h["hostname"].lower()], screen.age_of(view.records(h["host_id"]), now),
                  lease is not None and lease.holder == h["host_id"])
        for h in rows if h["machine_id"] == m["machine_id"]]) for m in host_map["machines"]]

    # With no tailnet this machine cannot be named, so it is not called foreign.
    own_name = tailnet.here.name.lower() if tailnet.here is not None else None
    is_host = own_name is None or own_name in states
    here = Here(is_host, tailnet.probe,
                probes.github(run, host_map["machine_account"]) if is_host else _NOT_RUN,
                probes.agent(run) if is_host else _NOT_RUN)
    bridge = host_map["phone_bridge_machine"]
    on_bridge = own_name is not None and _bridge_name(host_map) == own_name
    foreign = tuple(n.name for n in tailnet.peers if n.name.lower() not in states)
    said = newest(view, host_map)
    return Network(view.halted(), lease, machines, here, bridge, phone_probe() if on_bridge else _NOT_RUN, foreign,
                   holder_words(said, screen.short) if said is not None else "",
                   tuple(sorted(retired([r for h in rows for r in view.records(h["host_id"])]))))


def _full(machine: MachineState) -> list[str]:
    lines = [machine.machine_id]
    for h in machine.hosts:
        mark = " [C]" if h.conductor else ""
        name = screen.short(h.host_id).ljust(screen.NAME_WIDTH)
        lines.append(f" {name} {h.state} {screen.age_text([h.age])}{mark}")
    return lines


def _folded(machine: MachineState) -> str:
    count = len(machine.hosts)
    states = {h.state for h in machine.hosts}
    if len(states) == 1:
        what = f"{states.pop()} {count} host{'' if count == 1 else 's'}"
    else:
        what = f"{sum(h.state == 'answers' for h in machine.hosts)}/{count} answer"
    mark = " [C]" if any(h.conductor for h in machine.hosts) else ""
    return f"{machine.machine_id} {what} {screen.age_text([h.age for h in machine.hosts])}{mark}"


def render(network: Network, width: int = screen.WIDTH, height: int = screen.HEIGHT) -> list[str]:
    head = screen.halt_lines(network.halt)
    if network.lease is not None:
        head.append(f"conductor {screen.short(network.lease.holder)} #{network.lease.fencing_number}")
    if network.machines is None:
        return screen.fit(head + ["no valid host map"], width)

    here = network.here
    tail = ["here: not a host"]
    if here.is_host:
        tail = [f"here: tailnet {here.tailnet.result} github {here.github.result}", f"      agent {here.agent.result}"]
    tail.append(f"phone {network.phone_machine} {network.phone.result} {network.holder}".rstrip())
    tail += [f"retired: {screen.short(host)}" for host in network.retired]

    full = [line for machine in network.machines for line in _full(machine)]
    folded = [_folded(machine) for machine in network.machines]
    named = [f"{name[:width - len(' not a host')]} not a host" for name in network.foreign]
    counted = [f"+{len(named)} not a host"] if named else []
    room = height - len(head) - len(tail)
    for body, foreign in ((full, named), (full, counted), (folded, named), (folded, counted)):
        if len(body) + len(foreign) <= room:
            break
    else:
        body, foreign = screen.cut(folded, room - len(counted), "machines"), counted
    return screen.fit(head + body + tail + foreign, width)


def one_host(view, run: probes.Run, phone_probe: Callable[[], probes.Probe], name: str) -> screen.Answer:
    """All that this machine can tell of one host, each thing with its whole reason."""
    host_map, lease = view.host_map(), view.lease()
    if host_map is None:
        return screen.Answer(["no valid host map"], {"error": "no valid host map"}, 1)
    # A whole id is first, since the short name of one host can be the id of another.
    row = next((h for shown in (str, screen.short) for h in host_map["hosts"] if shown(h["host_id"]) == name), None)
    if row is None:
        why = f"{name} is no host. Hosts: {', '.join(screen.short(h['host_id']) for h in host_map['hosts'])}"
        return screen.Answer(screen.wrap(why), {"error": why}, 1)
    tailnet, hostname, platform = probes.tailnet(run), row["hostname"].lower(), host_platform()
    (state, why), age = _state(run, tailnet, hostname), screen.age_of(view.records(row["host_id"]), view.now())
    own_name = tailnet.here.name if tailnet.here is not None else os_hostname(platform)
    here, said = {}, None
    # A WSL host has the name of its Windows machine, and other logins.
    if own_name is not None and own_name.lower() == hostname and platform == row["platform"]:
        here = {"tailnet": tailnet.probe, "github": probes.github(run, host_map["machine_account"]), "agent": probes.agent(run)}
        if _bridge_name(host_map) == hostname:
            here["phone"], said = phone_probe(), newest(view, host_map)
    conducts = lease.fencing_number if lease is not None and lease.holder == row["host_id"] else None
    seconds, readable = age
    told = [f"{row['host_id']}, {row['platform']} on {row['machine_id']}", f"{state}: {why}" if why else state,
            f"newest record {screen.ago(seconds)} ago" if seconds is not None else
            "no record" if readable else "its newest record has no time"]
    told += [f"conductor #{conducts}"] if conducts is not None else []
    told += [f"{what} {probe.result}{f': {probe.why}' if probe.why else ''}" for what, probe in here.items()]
    holder, halt = holder_words(said, screen.short) if said is not None else None, view.halted()
    told += [f"phone {holder}"] if holder is not None else []
    lines = [line for text in screen.halt_lines(halt) + told for line in screen.wrap(text)]
    return screen.Answer(lines, {"host_id": row["host_id"], "platform": row["platform"], "machine_id": row["machine_id"], "state": state,
                                 "why": why, "age_s": seconds, "conductor": conducts, "phone_holder": holder,
                                 "halt": asdict(halt) if halt is not None else None,
                                 "here": {what: asdict(probe) for what, probe in here.items()}})


def _show(view, height: int, args) -> screen.Answer:
    if args.host is not None:
        return one_host(view, probes.run_tool, probes.phone, args.host)
    network = gather(view, probes.run_tool, probes.phone)
    return screen.Answer(render(network, height=height), asdict(network), 0 if network.machines is not None else 1)


def main(argv: list[str]) -> int:
    return screen.run_command("/vadgr network", argv, _show,
                              lambda parser: parser.add_argument("--host", help="one host, with the whole reasons"))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
