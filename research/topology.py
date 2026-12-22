"""A small, declarative graph. Only the local renderer produces graphics or XML."""

import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from fde.browser import AZURE_ICONS
from fde.runtime import SourceError, public_question
from research.editor_design import unique_review_fields


ICONS = {
    **AZURE_ICONS,
    'vm': 'compute/Virtual_Machine', 'aks': 'compute/Kubernetes_Services',
    'function': 'compute/Function_Apps', 'registry': 'containers/Container_Registries',
    'sql': 'databases/SQL_Database', 'postgres': 'databases/Azure_Database_PostgreSQL_Server',
    'cosmos': 'databases/Azure_Cosmos_DB', 'event_hubs': 'analytics/Event_Hubs',
    'firewall': 'networking/Firewalls', 'load_balancer': 'networking/Load_Balancers',
    'app_gateway': 'networking/Application_Gateways', 'gateway': 'networking/Virtual_Network_Gateways',
    'expressroute': 'networking/ExpressRoute_Circuits', 'dns': 'networking/DNS_Zones',
    'private_endpoint': 'networking/Private_Endpoint', 'front_door': 'networking/Front_Doors',
    'nat': 'networking/NAT', 'nsg': 'networking/Network_Security_Groups',
    'api_management': 'integration/API_Management_Services', 'entra': 'other/Entra_Identity',
    'monitor': 'management_governance/Monitor', 'application_insights': 'devops/Application_Insights',
    'site': 'general/Location', 'local_gateway': 'networking/Local_Network_Gateways',
    'bastion': 'networking/Bastions', 'public_ip': 'networking/Public_IP_Addresses',
    'dns_resolver': 'networking/DNS_Private_Resolver', 'private_link': 'networking/Private_Link',
    'virtual_wan': 'networking/Virtual_WANs', 'virtual_hub': 'networking/Virtual_WAN_Hub',
    'peering': 'other/Peerings',
    'management_group': 'general/Management_Groups', 'subscription': 'general/Subscriptions',
    'domain_services': 'identity/Entra_Domain_Services', 'virtual_desktop': 'other/Windows_Virtual_Desktop',
    'recovery_vault': 'storage/Recovery_Services_Vaults',
}

MAX_VIEWS = 4
DESIGN_VIEWS = 6
GUIDANCE = """
For an architecture, network topology, or a question about how components connect, include a diagram of the
recommended design alongside the written answer. Omit it for unrelated questions. Put the diagram blocks at
the end, without a separate heading or text drawing. Each view is one fenced fde-topology block containing
JSON (no comments, HTML, URLs, citations, SVG or XML):
```fde-topology
{"title":"Short title","nodes":[{"id":"a","label":"Source","kind":"external"},{"id":"b","label":"Target","kind":"other"}],"edges":[{"source":"a","target":"b","label":"Flow"}]}
```
Replace the example with the actual design. Use 2-16 connected nodes with unique short ASCII ids and 1-24
directed edges. Label each connection with its purpose or known protocol and port. Optional edge kind:
traffic (default), data, control, blocked, or contains for a hierarchy (parent to child, such as management
groups to subscriptions). Set bidirectional:true only for a two-way relationship.
For a node inside a VNet include optional vnet and subnet string fields, using identical names for shared
boundaries. Do not place a service inside a subnet just because it has a private endpoint there. Use labels
under 48 characters. Pick the closest service kind, distinguishing external sites and local gateways from
Azure services. Represent each component once per view and use boundaries for containment. Configuration
links are control edges, not traffic hops. Never add unrequested workloads or invent details to fill a diagram.
Include only relationships supported by the answer.
Node kinds: """ + ', '.join(ICONS) + '.'

def view_guidance(count):
    return GUIDANCE + f"""
One view for a simple path. For dense or overlapping flows, split into complementary views in this answer
(up to {count}): topology first, then requested flows such as traffic routing or private DNS resolution.
Keep both directions of the same flow together. Give each connected graph a distinct title. Draw just
the components needed for that view. Reuse an earlier component by its ID string in the nodes array of
later views (e.g. "nodes":["a","b"]); use full objects for new nodes. Never change shared definitions.
Use short labels; no headings or introductions to the blocks. The viewer supplies titles and captions."""


VIEW_GUIDANCE = view_guidance(MAX_VIEWS)

DESIGN_GUIDANCE = view_guidance(DESIGN_VIEWS) + """
This is the diagram step of an integrated design: return only the fenced blocks, without prose. Give each
architecture area the request covers its own view, in this order when the decisions support it: management
group and subscription hierarchy (contains edges from the tenant root through management groups to
subscriptions); network and hybrid connectivity (hub, spokes, subnets, gateways, firewall, sites and user
access); identity and access; DNS resolution; resilience, backup and monitoring. Split a large view instead
of dropping components. Draw the recommended design from the supplied decisions, label conditional paths
and mark blocked connections blocked. Never diagram a rejected option as recommended, and never draw
requirement IDs, checks or review notes as components."""

Identifier = Annotated[str, Field(pattern=r'^[A-Za-z][A-Za-z0-9_-]{0,31}$')]
Label = Annotated[str, Field(min_length=1, max_length=72, pattern=r'^[^<>\x00-\x1f]+$')]


class Node(BaseModel, extra='forbid', strict=True, str_strip_whitespace=True):
    id: Identifier
    label: Label
    kind: Identifier = 'other'
    vnet: Label | None = None
    subnet: Label | None = None


class Edge(BaseModel, extra='forbid', strict=True, str_strip_whitespace=True):
    source: Identifier
    target: Identifier
    label: Label
    kind: Literal['traffic', 'data', 'control', 'blocked', 'contains'] = 'traffic'
    bidirectional: bool = False


class Topology(BaseModel, extra='forbid', strict=True, str_strip_whitespace=True):
    title: Label
    nodes: list[Node] = Field(min_length=2, max_length=16)
    edges: list[Edge] = Field(min_length=1, max_length=24)

    @model_validator(mode='after')
    def validate_graph(self):
        nodes = {node.id for node in self.nodes}
        if len(nodes) != len(self.nodes) or any(node.subnet and not node.vnet for node in self.nodes):
            raise ValueError('Invalid component or boundary.')
        if any(edge.source == edge.target for edge in self.edges):
            raise ValueError('Invalid self connection.')
        connected = {self.nodes[0].id}
        for _ in self.nodes:
            for edge in self.edges:
                if edge.source in connected or edge.target in connected:
                    connected.update((edge.source, edge.target))
        if connected != nodes or any(edge.source not in nodes or edge.target not in nodes for edge in self.edges):
            raise ValueError('Unknown or disconnected component.')
        return self

    def public_view(self):
        encoded = self.model_dump_json()
        public_question(encoded)
        if re.search(r'\b(?:MS|EXT)\d+:P\d+\b', encoded):
            raise ValueError('Use passage IDs in the answer, not in the graph.')
        return self.model_dump(exclude_none=True)


def split_dense_view(view):
    """Partition a single crowded view without inventing paths or losing any connection."""
    hierarchy = all(edge['kind'] == 'contains' for edge in view['edges'])
    if hierarchy or len(view['nodes']) <= 8 and len(view['edges']) <= 10:
        return [view]
    kinds = {node['id']: node['kind'] for node in view['nodes']}

    def layer(edge):
        if {kinds[edge['source']], kinds[edge['target']]} & {'dns', 'dns_resolver'}:
            return 'DNS'
        return 'Configuration' if edge['kind'] == 'control' else 'Connectivity'

    pending = sorted(view['edges'], key=lambda edge: layer(edge) != 'Connectivity')
    parts = []
    while pending:
        if len(parts) == MAX_VIEWS:
            return [view]
        first = pending.pop(0)
        edges = [first]
        ids = {first['source'], first['target']}
        while len(edges) < 8:
            adjacent = [edge for edge in pending if edge['source'] in ids or edge['target'] in ids]
            if not adjacent:
                break
            next_edge = min(adjacent, key=lambda edge: layer(edge) != layer(first))
            if len(edges) >= 3 and layer(next_edge) != layer(first):
                break
            pending.remove(next_edge)
            edges.append(next_edge)
            ids.update((next_edge['source'], next_edge['target']))
        parts.append((ids, edges))
    if len(parts) == 1:
        return [view]
    views = []
    for index, (ids, edges) in enumerate(parts, 1):
        title = f'{index}. {layer(edges[0])}: {view["title"]}'[:72]
        nodes = [node for node in view['nodes'] if node['id'] in ids]
        views.append(Topology(title=title, nodes=nodes, edges=edges).public_view())
    return views


def extract(text, *, multiple=False, limit=MAX_VIEWS):
    opening = re.compile(r'^```fde-topology[ \t]*\r?$', re.M | re.I)
    closing = re.compile(r'^```[ \t]*\r?$', re.M)
    views, parts, result, components = [], [], {}, {}
    position = 0
    while start := opening.search(text, position):
        parts.append(text[position:start.start()].strip())
        end = closing.search(text, start.end())
        if not end:
            result['topology_error'] = True
            position = len(text)
            break
        position = end.end()
        if len(views) >= (limit if multiple else 1) or end.start() - start.end() > 16000:
            result['topology_error'] = True
            continue
        try:
            data = json.loads(text[start.end():end.start()], object_pairs_hook=unique_review_fields)
            if multiple and components and isinstance(data, dict) and isinstance(data.get('nodes'), list):
                data['nodes'] = [components.get(node, node) if isinstance(node, str) else node for node in data['nodes']]
            diagram = Topology.model_validate(data)
            if any(view['title'] == diagram.title for view in views):
                raise ValueError('Duplicate view title.')
            if any(node.id in components and components[node.id] != node for node in diagram.nodes):
                raise ValueError('Inconsistent component across views.')
            views.append(diagram.public_view())
            components.update({node.id: node for node in diagram.nodes})
        except (SourceError, ValueError, RecursionError):
            result['topology_error'] = True
    if not parts:
        return text, {}
    if multiple and len(views) == 1:
        views = split_dense_view(views[0])
    if views:
        result['topology'] = views[0]
        if len(views) > 1:
            result['additional_views'] = views[1:]
    parts.append(text[position:].strip())
    if not parts[-1]:
        for index in range(len(parts) - 2, -1, -1):
            prior, _, last = parts[index].rpartition('\n')
            if prior and re.fullmatch(r'#{1,6}[ \t]+[^\n]+', last):
                parts[index] = prior.rstrip()
            if parts[index]:
                break
    return '\n\n'.join(filter(None, parts)), result