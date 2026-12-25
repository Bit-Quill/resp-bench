"""Test the Linux topology and placement policy without an EC2 instance."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from subprocess import CalledProcessError, run

import pytest


AWS_DIR = Path(__file__).resolve().parents[1]
SPEC = spec_from_file_location("resp_bench_placement", AWS_DIR / "placement.py")
placement = module_from_spec(SPEC)
SPEC.loader.exec_module(placement)


def write(root, name, text):
    file = root / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


def topology(root, nodes):
    write(root, "node/has_memory", ",".join(map(str, nodes)))
    for node, cores in nodes.items():
        write(root, f"node/node{node}/cpulist", ",".join(str(cpu) for core in cores for cpu in core))
        for core in cores:
            for cpu in core:
                write(root, f"cpu/cpu{cpu}/topology/thread_siblings_list", ",".join(map(str, core)))
    return root


def test_selects_node_by_physical_core_count_and_node_id(tmp_path):
    sysfs = topology(tmp_path, {2: [(0, 4), (1, 5), (2, 6)], 7: [(3,), (8,), (9,), (10,)]})

    assert placement.select_cpus(sysfs, set(range(11)), {2, 7}) == (7, [3, 8], [9, 10])
    assert placement.select_cpus(sysfs, set(range(10)), {2, 7}) == (2, [0, 4], [1, 2, 5, 6])


def test_single_node_caps_the_server_at_four_cores(tmp_path):
    sysfs = topology(tmp_path, {0: [(i, i + 12) for i in range(12)]})

    node, server, client = placement.select_cpus(sysfs, set(range(24)), {0})

    assert node == 0
    assert server == [0, 1, 2, 3, 12, 13, 14, 15]
    assert set(client) == set(range(24)) - set(server)


def test_restricted_cpu_and_memory_masks_trim_siblings_and_nodes(tmp_path):
    sysfs = topology(tmp_path, {0: [(0, 4), (1, 5), (2, 6)], 4: [(3, 7), (8, 9)]})

    assert placement.select_cpus(sysfs, {0, 1, 2, 3, 7, 9}, {4}) == (4, [3, 7], [9])
    with pytest.raises(ValueError, match="no NUMA node has both allowed CPUs and allowed memory"):
        placement.select_cpus(sysfs, {0, 1, 2}, {4})


@pytest.fixture
def host(tmp_path, monkeypatch):
    def configure(cores, memory_error=None):
        cpus = {cpu for core in cores for cpu in core}
        monkeypatch.setattr(placement, "SYSFS", topology(tmp_path, {0: cores}))
        write(tmp_path, "status", "Mems_allowed_list:\t0\n")
        monkeypatch.setattr(placement, "PROC_STATUS", tmp_path / "status")
        monkeypatch.setattr(placement.os, "sched_getaffinity", lambda _pid: cpus, raising=False)
        pins = []
        monkeypatch.setattr(placement, "pin", pins.append)

        def probe(command, *, check):
            assert command == ["numactl", "--membind=0", "--", "true"]
            assert check
            if memory_error:
                raise memory_error

        monkeypatch.setattr(placement.subprocess, "run", probe)
        return pins

    return configure


def test_auto_shares_one_physical_core_even_with_smt(host):
    host([(2, 6)])

    result = placement.prepare("auto")

    assert result["server_cpus"] == result["client_cpus"] == [2, 6]
    assert result["fallback_reason"] == "only one physical core is available on the selected node"
    assert result["memory_policy"] == "bind"


def test_required_rejects_one_physical_core_before_launch(host):
    pins = host([(2, 6)])

    result = placement.prepare("required")

    assert "at least two physical cores" in result["setup_error"]
    assert pins == []


def test_required_verifies_both_cpu_sets_and_memory_binding(host):
    pins = host([(2, 6), (3, 7)])

    result = placement.prepare("required")

    assert pins == [{2, 6}, {3, 7}, {2, 3, 6, 7}]
    assert result["memory_policy"] == "bind"
    assert result["fallback_reason"] is None


@pytest.mark.parametrize("error", [FileNotFoundError("numactl"), CalledProcessError(1, "numactl")])
def test_auto_keeps_cpu_affinity_when_required_memory_binding_fails(host, error):
    host([(0,), (1,)], memory_error=error)

    auto = placement.prepare("auto")
    required = placement.prepare("required")

    assert auto["server_cpus"] == [0]
    assert auto["client_cpus"] == [1]
    assert auto["memory_policy"] == "default"
    assert "memory binding unavailable" in auto["fallback_reason"]
    assert "could not bind memory" in required["setup_error"]


@pytest.mark.parametrize("args, mode", [([], "auto"), (["--placement-mode", "required"], "required")])
def test_manual_launch_passes_placement_mode(args, mode):
    result = run(["bash", str(AWS_DIR / "bench-aws.sh"), "deploy", "--dry-run", *args],
                 capture_output=True, text=True, check=True)

    assert f"PlacementMode={mode}" in result.stdout
