"""Tests des analyseurs du backend réel.

**Nature des fixtures** : les sorties ci-dessous sont écrites au format documenté
de Slurm et d'infiniband-diags, pas capturées sur un cluster en fonctionnement.
Ces tests valident donc la logique d'analyse (clés/valeurs, plages de noms,
états, ports HCA) et les garde-fous, pas le comportement d'un cluster réel — cela
reste à faire sur le lab niveau 0+.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import pathlib
import shutil
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "agent"))

from nouslab.live import (LiveCluster, LiveError, expand_hostlist, map_state,  # noqa: E402
                          parse_ibstat, parse_scontrol_job, parse_scontrol_kv,
                          parse_scontrol_node, parse_sinfo_nodes, parse_sminfo,
                          parse_topology_conf)

# --------------------------------------------------------------------- fixtures
SCONTROL_NODE = (
    "NodeName=gpu01 Arch=x86_64 CoresPerSocket=32 CPUAlloc=0 CPUEfctv=64 CPUTot=64 "
    "CPULoad=0.01 AvailableFeatures=(null) ActiveFeatures=(null) Gres=gpu:8 NodeAddr=gpu01 "
    "NodeHostName=gpu01 Version=25.05.4 OS=Linux 6.8.0-45-generic RealMemory=1024000 "
    "AllocMem=0 FreeMem=990000 Sockets=2 Boards=1 State=IDLE ThreadsPerCore=1 TmpDisk=0 "
    "Weight=1 Owner=N/A MCS_label=N/A Partitions=gpu BootTime=2026-12-01T08:12:00 "
    "SlurmdStartTime=2026-12-01T08:12:31 CfgTRES=cpu=64,mem=1024000M,billing=64,gres/gpu=8 "
    "AllocTRES= Reason=(null)")

SCONTROL_NODE_DRAINED = SCONTROL_NODE.replace(
    "NodeName=gpu01", "NodeName=gpu07").replace(
    "State=IDLE", "State=DRAINED").replace(
    "Reason=(null)", "Reason=Not responding")

SINFO = """gpu01|idle|gpu:h200:8|0/64/0/64|None
gpu02|allocated|gpu:h200:8|64/0/0/64|None
gpu07|down*|gpu:h200:8|0/64/0/64|Not responding
gpu08|drained|gpu:h200:8|0/64/0/64|ECC sur GPU3"""

SCONTROL_JOB = (
    "JobId=1045 JobName=vllm-bench UserId=alice(6885) GroupId=lab-a(64030) "
    "Priority=4294901286 Nice=0 Account=lab-a QOS=normal JobState=COMPLETING Reason=None "
    "Dependency=(null) Requeue=1 Restarts=0 BatchFlag=0 Reboot=0 ExitCode=0:0 "
    "RunTime=00:45:12 TimeLimit=02:00:00 SubmitTime=2026-12-03T10:20:00 "
    "StartTime=2026-12-03T10:20:02 Partition=gpu ReqNodeList=(null) ExcNodeList=(null) "
    "NodeList=gpu05 BatchHost=gpu05 NumNodes=1 NumCPUs=64 NumTasks=1 CPUs/Task=1 "
    "TRES=cpu=64,mem=1024000M,node=1,billing=64,gres/gpu=8 Command=/bin/sleep "
    "WorkDir=/home/alice")

IBSTAT = """mlx5_0
\tCA type: MT4129
\tNumber of ports: 1
\tFirmware version: 28.39.1002
\tNode GUID: 0x2c903000a4b0
\tPort 1:
\t\tState: Active
\t\tPhysical state: LinkUp
\t\tRate: 400
\t\tBase lid: 4
\t\tLMC: 0
\t\tSM lid: 1
\t\tLink layer: InfiniBand
mlx5_1
\tCA type: MT4129
\tNumber of ports: 1
\tPort 1:
\t\tState: Down
\t\tPhysical state: Polling
\t\tRate: 10
\t\tBase lid: 0
\t\tSM lid: 0"""

SMINFO = "sminfo: sm lid 1 sm guid 0x2c903000a4b0, activity count 264211 priority 15 state 3 SMINFO_MASTER"

TOPOLOGY_CONF = """# /etc/slurm/topology.conf
SwitchName=leaf1  Switches=spine[1-2]  Nodes=gpu[01-04]
SwitchName=leaf2  Switches=spine[1-2]  Nodes=gpu[05-08]
SwitchName=spine[1-2]"""


class TestParsers(unittest.TestCase):
    def test_scontrol_kv_keeps_values_with_spaces(self):
        kv = parse_scontrol_kv(SCONTROL_NODE)
        self.assertEqual(kv["NodeName"], "gpu01")
        self.assertEqual(kv["State"], "IDLE")
        self.assertEqual(kv["RealMemory"], "1024000")
        # OS=Linux 6.8.0-45-generic : la valeur contient une espace, elle ne doit
        # pas être coupée ni fabriquer une fausse clé.
        self.assertEqual(kv["OS"], "Linux 6.8.0-45-generic")
        self.assertNotIn("6.8.0-45-generic", kv)

    def test_reason_with_spaces_survives(self):
        kv = parse_scontrol_kv(SCONTROL_NODE_DRAINED)
        self.assertEqual(kv["Reason"], "Not responding")

    def test_node_parse(self):
        node = parse_scontrol_node(SCONTROL_NODE)
        self.assertEqual(node["state"], "idle")
        self.assertEqual(node["gres"]["gpu"], 8)
        self.assertEqual(node["cpus"], 64)
        self.assertEqual(node["memory_mb"], 1024000)
        self.assertEqual(node["partition"], "gpu")

    def test_node_drained_reason(self):
        node = parse_scontrol_node(SCONTROL_NODE_DRAINED)
        self.assertEqual(node["state"], "drained")
        self.assertEqual(node["drain_reason"], "Not responding")

    def test_sinfo_states(self):
        nodes = {n["name"]: n for n in parse_sinfo_nodes(SINFO)}
        self.assertEqual(nodes["gpu01"]["state"], "idle")
        self.assertEqual(nodes["gpu02"]["state"], "alloc")
        self.assertEqual(nodes["gpu07"]["state"], "down")
        self.assertEqual(nodes["gpu07"]["reason"], "Not responding")
        self.assertEqual(nodes["gpu08"]["state"], "drained")
        self.assertEqual(nodes["gpu08"]["reason"], "ECC sur GPU3")
        self.assertEqual(nodes["gpu01"]["gres"]["gpu"], 8)
        self.assertEqual(nodes["gpu01"]["cpus"], 64)

    def test_state_map_flags(self):
        self.assertEqual(map_state("idle*"), ("down", "Not responding"))
        self.assertEqual(map_state("drained~"), ("drained", "Scheduled for reboot"))
        self.assertEqual(map_state("allocated"), ("alloc", None))

    def test_job_parse(self):
        job = parse_scontrol_job(SCONTROL_JOB)
        self.assertEqual(job["id"], 1045)
        self.assertEqual(job["user"], "alice")
        self.assertEqual(job["account"], "lab-a")
        self.assertEqual(job["state"], "COMPLETING")
        self.assertEqual(job["nodes"], ["gpu05"])
        self.assertEqual(job["need_nodes"], 1)
        self.assertEqual(job["gpus"], 8)
        self.assertEqual(job["partition"], "gpu")

    def test_ibstat_ports(self):
        hcas = parse_ibstat(IBSTAT)
        self.assertEqual([h["hca"] for h in hcas], ["mlx5_0", "mlx5_1"])
        first = hcas[0]["ports"][0]
        self.assertEqual(first["state"], "Active")
        self.assertEqual(first["rate"], 400)
        self.assertEqual(first["lid"], 4)
        self.assertEqual(first["sm_lid"], 1)
        self.assertEqual(hcas[1]["ports"][0]["state"], "Down")

    def test_sminfo_master(self):
        info = parse_sminfo(SMINFO)
        self.assertTrue(info["master"])
        self.assertEqual(info["sm_lid"], "1")
        self.assertEqual(info["state"], "SUBNET_UP")

    def test_topology_and_hostlist(self):
        sw = parse_topology_conf(TOPOLOGY_CONF)
        self.assertEqual(sw["leaf1"], ["gpu01", "gpu02", "gpu03", "gpu04"])
        self.assertEqual(sw["leaf2"], ["gpu05", "gpu06", "gpu07", "gpu08"])
        self.assertEqual(sw["spine1"], [])
        self.assertEqual(sw["spine2"], [])
        self.assertEqual(expand_hostlist("gpu[01,03-04]"), ["gpu01", "gpu03", "gpu04"])
        self.assertEqual(expand_hostlist("gpu06"), ["gpu06"])


class TestGuards(unittest.TestCase):
    """Les garde-fous doivent tenir même sans Slurm installé : ils précèdent."""

    def test_mutations_refused_by_default(self):
        live = LiveCluster()
        for call in (lambda: live.drain("gpu01", "test"),
                     lambda: live.resume("gpu01"),
                     lambda: live.requeue(1045),
                     lambda: live.cancel(1045),
                     lambda: live.reconfigure()):
            with self.assertRaises(LiveError) as ctx:
                call()
            self.assertIn("lecture seule", str(ctx.exception))

    def test_drain_requires_reason_before_binary_lookup(self):
        live = LiveCluster(allow_mutations=True)
        with self.assertRaises(LiveError) as ctx:
            live.drain("gpu01", "")
        self.assertIn("motif", str(ctx.exception))

    def test_relink_escalates_instead_of_simulating(self):
        live = LiveCluster(allow_mutations=True)
        with self.assertRaises(LiveError) as ctx:
            live.relink("L07")
        self.assertIn("escalader", str(ctx.exception))

    def test_sync_topology_refuses_to_invent(self):
        live = LiveCluster(allow_mutations=True)
        with self.assertRaises(LiveError) as ctx:
            live.sync_topology()
        self.assertIn("ib2slurm.py", str(ctx.exception))

    def test_protected_nodes_shape_matches_policy(self):
        live = LiveCluster(protected_nodes=["login01"])
        self.assertEqual(live.state["nodes"], [{"name": "login01", "protected": True}])

    @unittest.skipUnless(shutil.which("scontrol"), "scontrol absent : test du bac à sable réel ignoré")
    def test_dry_run_builds_the_real_command(self):       # pragma: no cover
        live = LiveCluster(allow_mutations=True, dry_run=True)
        out = live.drain("gpu07", "lien IB Down")
        self.assertTrue(out["dry_run"])
        self.assertIn("NodeName=gpu07", out["command"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
