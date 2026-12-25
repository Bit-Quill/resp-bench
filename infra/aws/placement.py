"""Select and apply process placement for the Linux EC2 runner."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


SYSFS = Path("/sys/devices/system")
PROC_STATUS = Path("/proc/self/status")


def parse_cpu_list(value):
    cpus = set()
    for part in filter(None, value.strip().split(",")):
        first, _, last = part.partition("-")
        cpus.update(range(int(first), int(last or first) + 1))
    return cpus


def physical_cores(sysfs, node, allowed_cpus):
    node_cpus = (sysfs / f"node/node{node}/cpulist").read_text().strip()
    if not node_cpus:
        return []
    eligible_cpus = parse_cpu_list(node_cpus) & allowed_cpus
    cores = {
        frozenset(parse_cpu_list((sysfs / f"cpu/cpu{cpu}/topology/thread_siblings_list").read_text()) & eligible_cpus)
        for cpu in eligible_cpus
    }
    return sorted(cores, key=min)


def select_cpus(sysfs, allowed_cpus, allowed_nodes):
    memory_nodes = parse_cpu_list((sysfs / "node/has_memory").read_text())
    candidates = {
        node: physical_cores(sysfs, node, allowed_cpus)
        for node in sorted(memory_nodes & allowed_nodes)
    }
    node, cores = max(candidates.items(), key=lambda item: len(item[1]), default=(None, []))
    if not cores:
        raise ValueError("no NUMA node has both allowed CPUs and allowed memory")

    server_count = min(4, len(cores) // 2)
    server_cores = cores[:server_count] or cores
    client_cores = cores[server_count:]
    return node, sorted(set().union(*server_cores)), sorted(set().union(*client_cores))


def verify_affinity(cpus, pid=0):
    actual = os.sched_getaffinity(pid)
    if actual != cpus:
        raise ValueError(f"thread {pid or os.getpid()} has CPUs {sorted(actual)}, expected {sorted(cpus)}")


def pin(cpus):
    os.sched_setaffinity(0, cpus)
    verify_affinity(cpus)


def memory_command(node):
    return ["numactl", f"--membind={node}", "--"]


def prepare(mode):
    placement = {
        "requested_mode": mode,
        "numa_node": None,
        "server_cpus": [],
        "client_cpus": [],
        "memory_policy": None,
        "fallback_reason": None,
    }
    fallbacks = []
    try:
        allowed_cpus = os.sched_getaffinity(0)
        with PROC_STATUS.open() as status:
            allowed_nodes = next(line.split(":", 1)[1] for line in status if line.startswith("Mems_allowed_list:"))
        node, server, client = select_cpus(SYSFS, allowed_cpus, parse_cpu_list(allowed_nodes))
        placement["numa_node"] = node
        if server == client:
            if mode == "required":
                raise ValueError("required placement needs at least two physical cores on one eligible NUMA node")
            fallbacks.append("only one physical core is available on the selected node")
        try:
            pin(set(server))
            pin(set(client))
        finally:
            pin(allowed_cpus)
        placement.update(server_cpus=server, client_cpus=client)

        try:
            subprocess.run([*memory_command(node), "true"], check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            if mode == "required":
                raise ValueError(f"could not bind memory to NUMA node {node}: {error}") from error
            fallbacks.append(f"memory binding unavailable on NUMA node {node}: {error}")
            placement["memory_policy"] = "default"
        else:
            placement["memory_policy"] = "bind"
    except (OSError, ValueError, StopIteration) as error:
        placement["setup_error"] = str(error) or "Mems_allowed_list is missing from /proc/self/status"
    placement["fallback_reason"] = "; ".join(fallbacks) or None
    return placement


def verify_server(placement, pidfile):
    pid = int(pidfile.read_text())
    cpus = set(placement["server_cpus"])
    for task in Path(f"/proc/{pid}/task").iterdir():
        try:
            verify_affinity(cpus, int(task.name))
        except ProcessLookupError:
            # Background threads can exit while /proc is being read.
            if task.name == str(pid):
                raise
    if placement["requested_mode"] == "required":
        with Path(f"/proc/{pid}/numa_maps").open() as maps:
            policy = next((fields[1] for line in maps if "stack" in (fields := line.split())[2:]), None)
        if policy != f"bind:{placement['numa_node']}":
            raise ValueError(f"Valkey stack has memory policy {policy!r} on process {pid}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    plan = actions.add_parser("prepare")
    plan.add_argument("mode", choices=("auto", "required"))
    run = actions.add_parser("run")
    run.add_argument("placement", type=json.loads)
    run.add_argument("role", choices=("server", "client"))
    run.add_argument("command", nargs=argparse.REMAINDER)
    verify = actions.add_parser("verify-server")
    verify.add_argument("placement", type=json.loads)
    verify.add_argument("pidfile", type=Path)
    args = parser.parse_args()

    if args.action == "prepare":
        placement = prepare(args.mode)
        print(json.dumps(placement))
        return int("setup_error" in placement)

    try:
        if args.action == "verify-server":
            verify_server(args.placement, args.pidfile)
            return 0

        pin(set(args.placement[f"{args.role}_cpus"]))
        command = args.command
        if args.placement["memory_policy"] == "bind":
            command = [*memory_command(args.placement["numa_node"]), *command]
        os.execvp(command[0], command)
    except (OSError, ValueError) as error:
        print(f"placement: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
