#include <core.p4>
#include <v1model.p4>

const bit<16> TOPK_TYPE = 0x88b5;
const bit<8> TOPK_VERSION = 3;
const bit<64> SIGN_MASK = 0x8000000000000000;

header ethernet_t {
    bit<48> dst;
    bit<48> src;
    bit<16> etherType;
}

header candidate_t {
    bit<8> version;
    bit<8> flags;
    bit<64> epoch;
    bit<64> score;
    bit<32> source;
    bit<32> item;
}

struct headers_t {
    ethernet_t ethernet;
    candidate_t candidate;
}

struct metadata_t {
    bit<1> reserved;
}

parser PacketParser(packet_in pkt, out headers_t hdr, inout metadata_t meta,
                    inout standard_metadata_t sm) {
    state start {
        pkt.extract(hdr.ethernet);
        transition select(hdr.ethernet.etherType) {
            TOPK_TYPE: candidate;
            default: accept;
        }
    }
    state candidate {
        pkt.extract(hdr.candidate);
        transition accept;
    }
}

control Verify(inout headers_t hdr, inout metadata_t meta) {
    apply { }
}

control IngressPipe(inout headers_t hdr, inout metadata_t meta, inout standard_metadata_t sm) {
    action enforce_cutoff(bit<64> score, bit<32> source, bit<32> item, bit<1> discard) {
        bit<64> value = hdr.candidate.score ^ SIGN_MASK;
        bit<64> cutoff = score ^ SIGN_MASK;
        if (value < cutoff ||
            (value == cutoff && hdr.candidate.source > source) ||
            (value == cutoff && hdr.candidate.source == source && hdr.candidate.item > item)) {
            if (discard == 1) {
                mark_to_drop(sm);
            } else {
                hdr.candidate.flags = hdr.candidate.flags | 1;
            }
        }
    }

    table cutoffs {
        key = {
            hdr.candidate.epoch: exact;
        }
        actions = {
            enforce_cutoff;
            NoAction;
        }
        size = 1024;
        default_action = NoAction();
    }

    apply {
        if (sm.ingress_port == 0) {
            sm.egress_spec = 1;
        } else if (sm.ingress_port == 1) {
            sm.egress_spec = 0;
        } else {
            mark_to_drop(sm);
        }
        if (hdr.candidate.isValid() && hdr.candidate.version == TOPK_VERSION) {
            cutoffs.apply();
        }
    }
}

control EgressPipe(inout headers_t hdr, inout metadata_t meta, inout standard_metadata_t sm) {
    apply { }
}

control Compute(inout headers_t hdr, inout metadata_t meta) {
    apply { }
}

control Deparse(packet_out pkt, in headers_t hdr) {
    apply {
        pkt.emit(hdr.ethernet);
        pkt.emit(hdr.candidate);
    }
}

V1Switch(PacketParser(), Verify(), IngressPipe(), EgressPipe(), Compute(), Deparse()) main;
