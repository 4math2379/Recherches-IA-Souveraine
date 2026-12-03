"""nouslab — jumeau de cluster Slurm/InfiniBand et agent d'exploitation.

Point d'entrée bibliothèque :

    from nouslab import Twin, Registry, Agent, RulePlanner, AuditLog
    twin = Twin("lab/cluster.json")
    reg = Registry(twin, AuditLog())
    Agent(reg, RulePlanner("node_down", node="gpu07")).run("rétablir gpu07", "node_down")
"""
from .agent import Agent, RulePlanner, RunResult, Step
from .audit import AuditLog
from .policy import POLICY, Decision, Policy, RunContext
from .tools import Registry, ToolSpec
from .live import LiveCluster, LiveError
from .twin import Twin, TwinError

__all__ = ["Agent", "RulePlanner", "RunResult", "Step", "AuditLog", "Policy",
           "RunContext", "Decision", "POLICY", "Registry", "ToolSpec", "Twin", "TwinError",
           "LiveCluster", "LiveError"]
__version__ = "0.1.0"
