from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import networkx as nx

from src.detector.ewma import AlertEvent
from src.rca.topology import active_subgraph, build_5g_topology

HARD_FAILURE_METRICS = {"aegis5g_nf_up", "aegis5g_nf_paused"}


@dataclass
class CandidateScore:
    node: str
    score: float
    direct_alert: float
    explained_ratio: float
    earliest_onset: float
    causal_specificity: float


@dataclass
class RCAIncident:
    cluster_key: str
    root_cause_node: str
    suspected_fault_class: str
    confidence_score: float
    top3_candidates: list[dict]
    causal_chain_text: str
    raw_alerts: list[AlertEvent] = field(default_factory=list)
    suppressed_alerts: list[AlertEvent] = field(default_factory=list)

    @property
    def raw_alert_count(self) -> int:
        return len(self.raw_alerts)

    @property
    def suppressed_count(self) -> int:
        return len(self.suppressed_alerts)


class RCACorrelator:
    def __init__(
        self,
        window_seconds: float = 15.0,
        w_direct: float = 0.40,
        w_explained: float = 0.35,
        w_onset: float = 0.15,
        w_specificity: float = 0.10,
    ) -> None:
        self.window_seconds = window_seconds
        self.w_direct = w_direct
        self.w_explained = w_explained
        self.w_onset = w_onset
        self.w_specificity = w_specificity

    @staticmethod
    def _classify_fault(root_node: str, cluster_alerts: list[AlertEvent]) -> str:
        node_metrics = {a.metric_name for a in cluster_alerts if a.node == root_node}
        if root_node in {"upf-1", "upf-2"}:
            return "UPF_CRASH" if "aegis5g_nf_up" in node_metrics else "UPF_DEGRADATION"
        if root_node in {"amf", "smf"}:
            return "NF_STALL"
        if root_node in {"link-n3", "link-n2", "link-n4", "link-egress"}:
            return "LINK_IMPAIRMENT"
        if root_node == "gnb-1":
            return "RAN_FAILURE"
        return "UNKNOWN_DEGRADATION"

    def correlate(
        self,
        alerts: list[AlertEvent],
        active_upf: str = "upf-1",
        now: datetime | None = None,
    ) -> list[RCAIncident]:
        if not alerts:
            return []

        ref_now = now or max(a.fired_at for a in alerts)
        cutoff = ref_now - timedelta(seconds=self.window_seconds)
        # Keep active alerts within window (or still-firing sustained alerts)
        window_alerts = [a for a in alerts if a.is_active or a.fired_at >= cutoff]
        if not window_alerts:
            return []

        full_g = build_5g_topology(active_upf=active_upf)
        g = active_subgraph(full_g)

        alerted_nodes = {a.node for a in window_alerts if a.node in g}
        if not alerted_nodes:
            return []

        # Group alerted nodes into causally connected clusters via transitive ancestry
        # or a shared non-broad-leaf immediate dependency
        cluster_graph = nx.Graph()
        cluster_graph.add_nodes_from(alerted_nodes)
        alerted_list = sorted(alerted_nodes)
        descendants_map = {n: nx.descendants(g, n) for n in alerted_list}
        non_broad_succ = {
            n: {s for s in g.successors(n) if not g.nodes[s].get("broad_leaf", False)}
            for n in alerted_list
        }
        for i, u in enumerate(alerted_list):
            for v in alerted_list[i + 1 :]:
                if (
                    v in descendants_map[u]
                    or u in descendants_map[v]
                    or bool(non_broad_succ[u] & non_broad_succ[v])
                ):
                    cluster_graph.add_edge(u, v)

        incidents: list[RCAIncident] = []
        total_nodes = max(len(g.nodes), 1)

        for comp in nx.connected_components(cluster_graph):
            comp_alerted = alerted_nodes.intersection(comp)
            if not comp_alerted:
                continue

            comp_alerts = [a for a in window_alerts if a.node in comp_alerted]

            # Candidate set = alerted nodes + their immediate downstream dependencies
            candidates = set(comp_alerted)
            for n in comp_alerted:
                candidates.update(g.successors(n))

            # Earliest onset timestamp per node
            earliest_by_node: dict[str, datetime] = {}
            for a in comp_alerts:
                if a.node not in earliest_by_node or a.fired_at < earliest_by_node[a.node]:
                    earliest_by_node[a.node] = a.fired_at

            t_min = min(earliest_by_node.values())
            t_max = max(earliest_by_node.values())
            span = max((t_max - t_min).total_seconds(), 1.0)

            scored: list[CandidateScore] = []
            for c in sorted(candidates):
                node_alerts = [a for a in comp_alerts if a.node == c]
                has_direct = 1.0 if node_alerts else 0.0
                # Slight boost within DirectAlert when the node itself fired a hard UP/PAUSED alert
                has_hard = any(a.metric_name in HARD_FAILURE_METRICS for a in node_alerts)
                direct_term = 1.15 if has_hard else has_direct

                # Nodes explained by c = c itself + every upstream node depending on c
                explained_set = nx.ancestors(g, c) | {c}
                explained_ratio = len(comp_alerted.intersection(explained_set)) / len(comp_alerted)

                # Earliest onset score (1.0 for earliest alerting node, 0.0 if silent)
                if c in earliest_by_node:
                    dt = (earliest_by_node[c] - t_min).total_seconds()
                    onset_score = 1.0 - (dt / span) if t_max > t_min else 1.0
                else:
                    onset_score = 0.0

                # Causal specificity: penalize overly broad downstream leaves when not directly alerting
                ancestor_frac = len(nx.ancestors(g, c)) / total_nodes
                is_broad_leaf = bool(g.nodes[c].get("broad_leaf", False))
                specificity = max(0.0, 1.0 - ancestor_frac)
                if is_broad_leaf and not node_alerts:
                    specificity *= 0.2

                total = (
                    self.w_direct * direct_term
                    + self.w_explained * explained_ratio
                    + self.w_onset * onset_score
                    + self.w_specificity * specificity
                )
                scored.append(
                    CandidateScore(
                        node=c,
                        score=round(total, 4),
                        direct_alert=round(direct_term, 3),
                        explained_ratio=round(explained_ratio, 3),
                        earliest_onset=round(onset_score, 3),
                        causal_specificity=round(specificity, 3),
                    )
                )

            scored.sort(key=lambda s: (-s.score, -s.direct_alert, -s.explained_ratio, s.node))
            winner = scored[0]
            fault_class = self._classify_fault(winner.node, comp_alerts)

            # Root alerts belong to the winner; all other correlated alerts are suppressed symptoms
            root_alerts = [a for a in comp_alerts if a.node == winner.node]
            suppressed = [a for a in comp_alerts if a.node != winner.node]
            if len(root_alerts) > 1:
                # Keep primary alert on root node, suppress redundant duplicate signals on same node
                suppressed.extend(root_alerts[1:])

            symptom_desc = ", ".join(
                f"{a.node}:{a.metric_name.replace('aegis5g_', '')}={a.observed_value}"
                for a in suppressed[:5]
            )
            chain = (
                f"{winner.node} [{fault_class}] (score={winner.score:.2f}) -> "
                f"collapsed {len(comp_alerts)} raw alerts ({len(suppressed)} suppressed)"
            )
            if symptom_desc:
                chain += f": {symptom_desc}"

            incidents.append(
                RCAIncident(
                    cluster_key=f"{winner.node}:{fault_class}",
                    root_cause_node=winner.node,
                    suspected_fault_class=fault_class,
                    confidence_score=min(1.0, winner.score),
                    top3_candidates=[
                        {
                            "node": s.node,
                            "score": s.score,
                            "direct": s.direct_alert,
                            "explained": s.explained_ratio,
                        }
                        for s in scored[:3]
                    ],
                    causal_chain_text=chain,
                    raw_alerts=comp_alerts,
                    suppressed_alerts=suppressed,
                )
            )

        return incidents
