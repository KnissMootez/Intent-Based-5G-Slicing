"""Ryu controller for intent-based slicing (OpenFlow 1.3).

Base plumbing reused from SDN-Dynamic-Firewall (add_flow, datapath tracking).
Forwarding is proactive: every route comes precomputed from the topology file
(slicing/topology.py -> TOPOLOGY_FILE JSON) and is installed when a switch
connects. Nothing is ever flooded: ARP is answered by the controller (proxy
ARP), so the loop formed by the fast and slow paths is safe.

Pipeline:
    table 0 (classify): a slice's traffic gets its queue and its path
                        (path id in the metadata field); everything else gets
                        the default path. ARP goes to the controller.
    table 1 (forward):  destination IP + path -> output port

Slices come from SLICES_FILE at startup and can be changed at runtime through
a REST API (default port 8080, `--wsapi-port` to change):
    GET    /slices          list active slices
    POST   /slices          add or replace: {"name", "src_ip", "dst_ip", "queue_id", "path"?,
                            "isolated"?}
    DELETE /slices/<name>   remove one

Runs in the Ryu env (Python 3.9):
    TOPOLOGY_FILE=runs/controller-topology.json ryu-manager controller/slicing_controller.py
"""

import json
import os

from ryu.app.wsgi import ControllerBase, WSGIApplication, route
from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, DEAD_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from ryu.lib.packet import arp, ether_types, ethernet, packet
from ryu.ofproto import ofproto_v1_3
from webob import Response

TABLE_CLASSIFY = 0
TABLE_FORWARD = 1
ALL_BITS = 0xFFFFFFFFFFFFFFFF

# OpenFlow priorities: higher wins
PRIO_ARP = 5000  # ARP to the controller, which answers it
PRIO_SLICE = 1000  # slice traffic: queue + path
PRIO_ISOLATION = 800  # anything else to or from an isolated slice's hosts: drop
PRIO_BACKGROUND = 500  # best-effort test traffic pinned to a path
PRIO_LOCAL = 30  # destination host is attached to this switch
PRIO_ROUTE = 20  # destination + path -> next hop
PRIO_MISS = 0

SLICE_FIELDS = ("name", "src_ip", "dst_ip", "queue_id")


def load_json(path, key=None):
    with open(path) as f:
        data = json.load(f)
    return data[key] if key else data


class SlicingController(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]
    _CONTEXTS = {"wsgi": WSGIApplication}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.datapaths = {}  # dpid -> datapath
        topology = load_json(os.environ["TOPOLOGY_FILE"])
        self.path_ids = topology["path_ids"]
        self.default_path_id = topology["default_path_id"]
        self.macs = topology["macs"]  # ip -> mac, for proxy ARP
        self.forwarding = topology["forwarding"]
        self.background = topology["background"]
        slices_file = os.environ.get("SLICES_FILE")
        self.slices = {
            s["name"]: s for s in (load_json(slices_file, "slices") if slices_file else [])
        }
        self.logger.info("slices loaded: %s", list(self.slices) or "none")
        kwargs["wsgi"].register(SliceAPI, {"app": self})

    # ----------------------------------------------------------------- slices

    def path_id(self, slice_):
        return self.path_ids.get(slice_.get("path") or "", self.default_path_id)

    def add_slice(self, slice_):
        if slice_.get("path") and slice_["path"] not in self.path_ids:
            raise ValueError("unknown path {}".format(slice_["path"]))
        if slice_["name"] in self.slices:
            self.remove_slice(slice_["name"])
        self.slices[slice_["name"]] = slice_
        for datapath in self.datapaths.values():
            self.install_slice(datapath, slice_)

    def remove_slice(self, name):
        slice_ = self.slices.pop(name)
        for datapath in self.datapaths.values():
            for src, dst in (
                (slice_["src_ip"], slice_["dst_ip"]),
                (slice_["dst_ip"], slice_["src_ip"]),
            ):
                self.delete_flow(datapath, PRIO_SLICE, self.ip_pair(datapath, src, dst))
            if slice_.get("isolated"):
                for match in self.isolation_matches(datapath, slice_):
                    self.delete_flow(datapath, PRIO_ISOLATION, match)
        self.logger.info("slice %s removed", name)

    @staticmethod
    def isolation_matches(datapath, slice_):
        """All IP traffic from or to the slice's hosts; its own pair outranks these."""
        parser = datapath.ofproto_parser
        matches = []
        for host in (slice_["src_ip"], slice_["dst_ip"]):
            matches.append(parser.OFPMatch(eth_type=ether_types.ETH_TYPE_IP, ipv4_src=host))
            matches.append(parser.OFPMatch(eth_type=ether_types.ETH_TYPE_IP, ipv4_dst=host))
        return matches

    def install_slice(self, datapath, slice_):
        """Forward direction: queue + path. Return direction: same path, no queue."""
        parser = datapath.ofproto_parser
        if slice_.get("isolated"):
            for match in self.isolation_matches(datapath, slice_):
                # No instructions: OpenFlow drops the packet
                self.add_flow(datapath, PRIO_ISOLATION, match, [], table_id=TABLE_CLASSIFY)
        pid = self.path_id(slice_)
        src, dst = slice_["src_ip"], slice_["dst_ip"]
        queue = [parser.OFPActionSetQueue(slice_["queue_id"])]
        self.classify(datapath, PRIO_SLICE, self.ip_pair(datapath, src, dst), pid, queue)
        self.classify(datapath, PRIO_SLICE, self.ip_pair(datapath, dst, src), pid)
        self.logger.info(
            "slice %s on s%d: %s -> %s via queue %d, path %d",
            slice_["name"],
            datapath.id,
            src,
            dst,
            slice_["queue_id"],
            pid,
        )

    # ------------------------------------------------------------------ flows

    def add_flow(
        self,
        datapath,
        priority,
        match,
        actions,
        table_id=TABLE_FORWARD,
        goto_table=None,
        metadata=None,
    ):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        inst = []
        if actions:
            inst.append(parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS, actions))
        if metadata is not None:
            inst.append(parser.OFPInstructionWriteMetadata(metadata, ALL_BITS))
        if goto_table is not None:
            inst.append(parser.OFPInstructionGotoTable(goto_table))
        mod = parser.OFPFlowMod(
            datapath=datapath, table_id=table_id, priority=priority, match=match, instructions=inst
        )
        datapath.send_msg(mod)

    def delete_flow(self, datapath, priority, match, table_id=TABLE_CLASSIFY):
        ofproto = datapath.ofproto
        mod = datapath.ofproto_parser.OFPFlowMod(
            datapath=datapath,
            table_id=table_id,
            priority=priority,
            command=ofproto.OFPFC_DELETE_STRICT,
            out_port=ofproto.OFPP_ANY,
            out_group=ofproto.OFPG_ANY,
            match=match,
        )
        datapath.send_msg(mod)

    @staticmethod
    def ip_pair(datapath, src, dst):
        return datapath.ofproto_parser.OFPMatch(
            eth_type=ether_types.ETH_TYPE_IP, ipv4_src=src, ipv4_dst=dst
        )

    def classify(self, datapath, priority, match, path_id, actions=None):
        """Table 0 rule: tag matching traffic with a path, then forward it."""
        self.add_flow(
            datapath,
            priority,
            match,
            actions or [],
            table_id=TABLE_CLASSIFY,
            goto_table=TABLE_FORWARD,
            metadata=path_id,
        )

    # --------------------------------------------------------------- switches

    @set_ev_cls(ofp_event.EventOFPStateChange, [MAIN_DISPATCHER, DEAD_DISPATCHER])
    def _state_change_handler(self, ev):
        datapath = ev.datapath
        if ev.state == MAIN_DISPATCHER and datapath.id not in self.datapaths:
            self.datapaths[datapath.id] = datapath
            self.logger.info("switch connected: s%d", datapath.id)
        elif ev.state == DEAD_DISPATCHER and datapath.id in self.datapaths:
            del self.datapaths[datapath.id]
            self.logger.info("switch disconnected: s%d", datapath.id)

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def _switch_features_handler(self, ev):
        datapath = ev.msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        # Table 0: ARP to the controller; unclassified traffic takes the default path
        to_controller = [parser.OFPActionOutput(ofproto.OFPP_CONTROLLER, ofproto.OFPCML_NO_BUFFER)]
        arp_match = parser.OFPMatch(eth_type=ether_types.ETH_TYPE_ARP)
        self.add_flow(datapath, PRIO_ARP, arp_match, to_controller, table_id=TABLE_CLASSIFY)
        self.classify(datapath, PRIO_MISS, parser.OFPMatch(), self.default_path_id)
        for flow in self.background:
            for src, dst in ((flow["src_ip"], flow["dst_ip"]), (flow["dst_ip"], flow["src_ip"])):
                self.classify(
                    datapath, PRIO_BACKGROUND, self.ip_pair(datapath, src, dst), flow["path_id"]
                )

        # Table 1: precomputed routes. No entry = drop (nothing is ever flooded)
        routes = 0
        for entry in self.forwarding:
            if entry["dpid"] != datapath.id:
                continue
            output = [parser.OFPActionOutput(entry["port"])]
            if entry["path_id"] is None:
                match = parser.OFPMatch(eth_type=ether_types.ETH_TYPE_IP, ipv4_dst=entry["ip"])
                self.add_flow(datapath, PRIO_LOCAL, match, output)
            else:
                match = parser.OFPMatch(
                    eth_type=ether_types.ETH_TYPE_IP,
                    ipv4_dst=entry["ip"],
                    metadata=entry["path_id"],
                )
                self.add_flow(datapath, PRIO_ROUTE, match, output)
            routes += 1
        self.logger.info("s%d: %d routes installed", datapath.id, routes)

        for slice_ in self.slices.values():
            self.install_slice(datapath, slice_)

    # ---------------------------------------------------------------- proxy ARP

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def _packet_in_handler(self, ev):
        msg = ev.msg
        datapath = msg.datapath
        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)
        request = pkt.get_protocol(arp.arp)
        if eth is None or request is None or request.opcode != arp.ARP_REQUEST:
            return
        mac = self.macs.get(request.dst_ip)
        if mac is None:
            return  # not a host of this network: no answer
        reply = packet.Packet()
        reply.add_protocol(
            ethernet.ethernet(ethertype=ether_types.ETH_TYPE_ARP, dst=eth.src, src=mac)
        )
        reply.add_protocol(
            arp.arp(
                opcode=arp.ARP_REPLY,
                src_mac=mac,
                src_ip=request.dst_ip,
                dst_mac=request.src_mac,
                dst_ip=request.src_ip,
            )
        )
        reply.serialize()
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        out = parser.OFPPacketOut(
            datapath=datapath,
            buffer_id=ofproto.OFP_NO_BUFFER,
            in_port=ofproto.OFPP_CONTROLLER,
            actions=[parser.OFPActionOutput(msg.match["in_port"])],
            data=reply.data,
        )
        datapath.send_msg(out)


def json_response(body, status=200):
    return Response(
        status=status, content_type="application/json", charset="utf-8", text=json.dumps(body)
    )


class SliceAPI(ControllerBase):
    """REST API: change slices while the network runs."""

    def __init__(self, req, link, data, **config):
        super().__init__(req, link, data, **config)
        self.app = data["app"]

    @route("slices", "/slices", methods=["GET"])
    def list_slices(self, req, **kwargs):
        return json_response(list(self.app.slices.values()))

    @route("slices", "/slices", methods=["POST"])
    def add_slice(self, req, **kwargs):
        try:
            body = json.loads(req.body)
            slice_ = {field: body[field] for field in SLICE_FIELDS}
            if body.get("path"):
                slice_["path"] = body["path"]
            if body.get("isolated"):
                slice_["isolated"] = True
            self.app.add_slice(slice_)
        except (ValueError, KeyError) as e:
            return json_response({"error": f"bad slice: {e}"}, status=400)
        return json_response(slice_, status=201)

    @route("slices", "/slices/{name}", methods=["DELETE"])
    def delete_slice(self, req, name, **kwargs):
        if name not in self.app.slices:
            return json_response({"error": f"no slice {name}"}, status=404)
        self.app.remove_slice(name)
        return json_response({"removed": name})
