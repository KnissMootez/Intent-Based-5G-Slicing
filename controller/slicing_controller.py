"""Ryu controller for intent-based slicing (OpenFlow 1.3).

Base plumbing reused from SDN-Dynamic-Firewall: datapath tracking, table-miss,
ARP flooding and L2 learning.

Pipeline:
    table 0 (classify): slice traffic -> set_queue, then goto table 1
    table 1 (forward):  L2 learning picks the output port

Slices come from SLICES_FILE at startup, and can be changed at runtime
through a REST API (default port 8080, `--wsapi-port` to change):
    GET    /slices          list active slices
    POST   /slices          add or replace one: {"name", "src_ip", "dst_ip", "queue_id"}
    DELETE /slices/<name>   remove one

Runs in the Ryu env (Python 3.9):
    ryu-manager controller/slicing_controller.py
    SLICES_FILE=slices/stage1.json ryu-manager controller/slicing_controller.py
"""

import json
import os

from ryu.app.wsgi import ControllerBase, WSGIApplication, route
from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, DEAD_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from ryu.lib.packet import ether_types, ethernet, packet
from ryu.ofproto import ofproto_v1_3
from webob import Response

TABLE_CLASSIFY = 0
TABLE_FORWARD = 1

# OpenFlow priorities: higher wins
PRIO_ARP = 5000  # ARP always flooded, so hosts can always resolve each other
PRIO_SLICE = 1000  # slice classification
PRIO_L2 = 10  # learned best-effort forwarding
PRIO_MISS = 0  # table-miss

L2_IDLE_TIMEOUT = 30
L2_HARD_TIMEOUT = 60


SLICE_FIELDS = ("name", "src_ip", "dst_ip", "queue_id")


def load_slices(path):
    if not path:
        return []
    with open(path) as f:
        return json.load(f)["slices"]


class SlicingController(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]
    _CONTEXTS = {"wsgi": WSGIApplication}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.datapaths = {}  # dpid -> datapath
        self.mac_to_port = {}  # dpid -> {mac: port}
        self.slices = {s["name"]: s for s in load_slices(os.environ.get("SLICES_FILE"))}
        self.logger.info("slices loaded: %s", list(self.slices) or "none")
        kwargs["wsgi"].register(SliceAPI, {"app": self})

    # ----------------------------------------------------------------- slices

    def add_slice(self, slice_):
        if slice_["name"] in self.slices:
            self.remove_slice(slice_["name"])
        self.slices[slice_["name"]] = slice_
        for datapath in self.datapaths.values():
            self.install_slice(datapath, slice_)

    def remove_slice(self, name):
        slice_ = self.slices.pop(name)
        for datapath in self.datapaths.values():
            ofproto = datapath.ofproto
            mod = datapath.ofproto_parser.OFPFlowMod(
                datapath=datapath,
                table_id=TABLE_CLASSIFY,
                priority=PRIO_SLICE,
                command=ofproto.OFPFC_DELETE_STRICT,
                out_port=ofproto.OFPP_ANY,
                out_group=ofproto.OFPG_ANY,
                match=self.slice_match(datapath, slice_),
            )
            datapath.send_msg(mod)
        self.logger.info("slice %s removed", name)

    # ------------------------------------------------------------------ flows

    def add_flow(
        self,
        datapath,
        priority,
        match,
        actions,
        table_id=TABLE_FORWARD,
        goto_table=None,
        idle_timeout=0,
        hard_timeout=0,
    ):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        inst = []
        if actions:
            inst.append(parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS, actions))
        if goto_table is not None:
            inst.append(parser.OFPInstructionGotoTable(goto_table))
        mod = parser.OFPFlowMod(
            datapath=datapath,
            table_id=table_id,
            priority=priority,
            match=match,
            instructions=inst,
            idle_timeout=idle_timeout,
            hard_timeout=hard_timeout,
        )
        datapath.send_msg(mod)

    def delete_flows(self, datapath, match, table_id=None):
        ofproto = datapath.ofproto
        mod = datapath.ofproto_parser.OFPFlowMod(
            datapath=datapath,
            table_id=ofproto.OFPTT_ALL if table_id is None else table_id,
            command=ofproto.OFPFC_DELETE,
            out_port=ofproto.OFPP_ANY,
            out_group=ofproto.OFPG_ANY,
            match=match,
        )
        datapath.send_msg(mod)

    @staticmethod
    def slice_match(datapath, slice_):
        return datapath.ofproto_parser.OFPMatch(
            eth_type=ether_types.ETH_TYPE_IP,
            ipv4_src=slice_["src_ip"],
            ipv4_dst=slice_["dst_ip"],
        )

    def install_slice(self, datapath, slice_):
        parser = datapath.ofproto_parser
        match = self.slice_match(datapath, slice_)
        actions = [parser.OFPActionSetQueue(slice_["queue_id"])]
        self.add_flow(
            datapath, PRIO_SLICE, match, actions, table_id=TABLE_CLASSIFY, goto_table=TABLE_FORWARD
        )
        self.logger.info(
            "slice %s on s%d: %s -> %s via queue %d",
            slice_["name"],
            datapath.id,
            slice_["src_ip"],
            slice_["dst_ip"],
            slice_["queue_id"],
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
            self.mac_to_port.pop(datapath.id, None)
            self.logger.info("switch disconnected: s%d", datapath.id)

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def _switch_features_handler(self, ev):
        datapath = ev.msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        # Table 0: ARP is flooded right away (fine on a loop-free topology),
        # everything else that is not a slice goes on to forwarding
        match = parser.OFPMatch(eth_type=ether_types.ETH_TYPE_ARP)
        flood = [parser.OFPActionOutput(ofproto.OFPP_FLOOD)]
        self.add_flow(datapath, PRIO_ARP, match, flood, table_id=TABLE_CLASSIFY)
        self.add_flow(
            datapath,
            PRIO_MISS,
            parser.OFPMatch(),
            [],
            table_id=TABLE_CLASSIFY,
            goto_table=TABLE_FORWARD,
        )

        # Table 1: unknown destinations go to the controller
        to_controller = [parser.OFPActionOutput(ofproto.OFPP_CONTROLLER, ofproto.OFPCML_NO_BUFFER)]
        self.add_flow(datapath, PRIO_MISS, parser.OFPMatch(), to_controller)

        for slice_ in self.slices.values():
            self.install_slice(datapath, slice_)

    # ------------------------------------------------------------ L2 learning

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def _packet_in_handler(self, ev):
        msg = ev.msg
        datapath = msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        in_port = msg.match["in_port"]
        dpid = datapath.id

        eth = packet.Packet(msg.data).get_protocol(ethernet.ethernet)
        if eth is None or eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        ports = self.mac_to_port.setdefault(dpid, {})
        if eth.src not in ports:
            self.logger.info("learned %s on s%d port %d", eth.src, dpid, in_port)
        ports[eth.src] = in_port

        out_port = ports.get(eth.dst, ofproto.OFPP_FLOOD)
        actions = [parser.OFPActionOutput(out_port)]

        if out_port != ofproto.OFPP_FLOOD:
            match = parser.OFPMatch(in_port=in_port, eth_src=eth.src, eth_dst=eth.dst)
            self.add_flow(
                datapath,
                PRIO_L2,
                match,
                actions,
                idle_timeout=L2_IDLE_TIMEOUT,
                hard_timeout=L2_HARD_TIMEOUT,
            )

        data = msg.data if msg.buffer_id == ofproto.OFP_NO_BUFFER else None
        out = parser.OFPPacketOut(
            datapath=datapath,
            buffer_id=msg.buffer_id,
            in_port=in_port,
            actions=actions,
            data=data,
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
        except (ValueError, KeyError) as e:
            return json_response({"error": f"bad slice: {e}"}, status=400)
        self.app.add_slice(slice_)
        return json_response(slice_, status=201)

    @route("slices", "/slices/{name}", methods=["DELETE"])
    def delete_slice(self, req, name, **kwargs):
        if name not in self.app.slices:
            return json_response({"error": f"no slice {name}"}, status=404)
        self.app.remove_slice(name)
        return json_response({"removed": name})
