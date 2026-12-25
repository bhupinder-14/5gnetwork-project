import networkx as nx


def build_5g_topology(active_upf: str = "upf-1") -> nx.DiGraph:
    """
    Directed dependency graph G = (V, E) where edge u -> v means 'u depends on v'.
    A fault at v propagates symptoms upstream to all ancestors of v in G.
    """
    if active_upf not in {"upf-1", "upf-2"}:
        active_upf = "upf-1"
    standby_upf = "upf-2" if active_upf == "upf-1" else "upf-1"

    g = nx.DiGraph()

    nodes = [
        ("ue-1", {"role": "ue", "broad_leaf": False}),
        ("gnb-1", {"role": "ran", "broad_leaf": False}),
        ("link-n2", {"role": "transport_cp", "broad_leaf": False}),
        ("link-n3", {"role": "transport_up", "broad_leaf": False}),
        ("link-n4", {"role": "transport_pfcp", "broad_leaf": False}),
        ("amf", {"role": "control_plane", "broad_leaf": False}),
        ("smf", {"role": "control_plane", "broad_leaf": False}),
        ("nrf", {"role": "control_plane", "broad_leaf": True}),
        ("mongodb", {"role": "database", "broad_leaf": True}),
        ("upf-1", {"role": "user_plane", "broad_leaf": False}),
        ("upf-2", {"role": "user_plane", "broad_leaf": False}),
        ("egress-sink", {"role": "data_network", "broad_leaf": True}),
    ]
    g.add_nodes_from(nodes)

    # Active dependency edges
    edges = [
        ("ue-1", "gnb-1", {"interface": "Uu", "standby": False}),
        ("gnb-1", "link-n2", {"interface": "N2", "standby": False}),
        ("link-n2", "amf", {"interface": "N2", "standby": False}),
        ("amf", "nrf", {"interface": "SBI", "standby": False}),
        ("amf", "smf", {"interface": "N11", "standby": False}),
        ("smf", "nrf", {"interface": "SBI", "standby": False}),
        ("nrf", "mongodb", {"interface": "DB", "standby": False}),
        ("gnb-1", "link-n3", {"interface": "N3", "standby": False}),
        ("link-n3", active_upf, {"interface": "N3", "standby": False}),
        ("smf", "link-n4", {"interface": "N4", "standby": False}),
        ("link-n4", active_upf, {"interface": "N4", "standby": False}),
        (active_upf, "egress-sink", {"interface": "N6", "standby": False}),
        # Standby UPF path kept in graph with standby=True for topology inspection
        ("smf", standby_upf, {"interface": "N4-standby", "standby": True}),
        (standby_upf, "egress-sink", {"interface": "N6-standby", "standby": True}),
    ]
    g.add_edges_from(edges)
    return g


def active_subgraph(g: nx.DiGraph) -> nx.DiGraph:
    """Returns a view of G excluding standby-only edges for active-path causal attribution."""
    active_edges = [(u, v) for u, v, d in g.edges(data=True) if not d.get("standby", False)]
    sub = nx.DiGraph()
    sub.add_nodes_from(g.nodes(data=True))
    sub.add_edges_from((u, v, g.edges[u, v]) for u, v in active_edges)
    return sub


def serialize_topology(g: nx.DiGraph) -> dict:
    return {
        "nodes": [{"id": n, **attrs} for n, attrs in g.nodes(data=True)],
        "edges": [{"source": u, "target": v, **attrs} for u, v, attrs in g.edges(data=True)],
    }
