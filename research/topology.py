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
}

GUIDANCE = """
For an architecture, network topology, or a question about how components connect, include a diagram of the
recommended design alongside the written answer. Omit it for unrelated questions. End your final answer with
exactly one fenced fde-topology block containing JSON (no comments, HTML, URLs, citations, SVG or XML):
```fde-topology
{"title":"Short title","nodes":[{"id":"a","label":"Source","kind":"external"},{"id":"b","label":"Target","kind":"other"}],"edges":[{"source":"a","target":"b","label":"Flow"}]}
```
Replace the example with the actual design. Use 2-16 connected nodes with unique short ASCII ids and 1-24
directed edges. Label each connection with its purpose or known protocol and port. Optional edge kind:
traffic (default), data, control or blocked. Set bidirectional:true only for a two-way relationship.
For a node inside a VNet include optional vnet and subnet string fields, using identical names for shared
boundaries. Do not place a service inside a subnet just because it has a private endpoint there. Use labels
under 48 characters. Pick the closest service kind, distinguishing external sites and local gateways from
Azure services. Include only relationships supported by the answer; never invent details to fill a diagram.
Node kinds: """ + ', '.join(ICONS) + '.'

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
    kind: Literal['traffic', 'data', 'control', 'blocked'] = 'traffic'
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


def extract(text):
    opening = re.search(r'^```fde-topology[ \t]*\r?$', text, re.M | re.I)
    if not opening:
        return text, {}
    prose = text[:opening.start()].rstrip()
    tail = text[opening.end():]
    closing = re.search(r'^```[ \t]*\r?$', tail, re.M)
    if not closing:
        return prose, {'topology_error': True}
    prose = (prose + '\n\n' + tail[closing.end():].strip()).strip()
    if closing.start() <= 16000:
        try:
            data = json.loads(tail[:closing.start()], object_pairs_hook=unique_review_fields)
            diagram = Topology.model_validate(data)
            public_question(diagram.model_dump_json())
            return prose, {'topology': diagram.model_dump(exclude_none=True)}
        except (SourceError, ValueError, RecursionError):
            pass
    return prose, {'topology_error': True}