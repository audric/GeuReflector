"""Single source of truth for the test mesh topology.

Edit REFLECTORS and TEST_PEER below, then run `python3 generate_configs.py`
to regenerate configs/ and docker-compose.test.yml.  The test harness
(test_trunk.py) imports this module at runtime so everything stays in sync.
"""

# ---------------------------------------------------------------------------
# Mesh topology — edit these to change prefixes / add reflectors
# ---------------------------------------------------------------------------

REFLECTORS = {
    #  name       prefixes (list)          host-port-base       redis
    # `a` also carries LOCAL_ALIASES so tests/test_alias.py can verify the
    # local-alias feature (short local TG re-homed under an owned prefix):
    #   8            <-> 1220008  (two-way)
    #   90 (/out)    <-> 1220090  (export only: local TG 90 -> mesh, no fold-in)
    #   91 (/in)     <-> 1220091  (import only: mesh -> local TG 91, no publish)
    "a": {"prefix": ["122"],  "trunk_port_base": 15000,
          "local_aliases": "8:1220008,90:1220090/out,91:1220091/in"},
    "b": {"prefix": ["121"],  "trunk_port_base": 25000},
    "c": {"prefix": ["1"],    "trunk_port_base": 35000},
    # `d` is sparse-trunked: only connects to `b`. With prefix `1219`
    # (sub-prefix of b's `121`), it lets test_37 verify gateway forwarding
    # — a's audio for TG `121950` must reach d via the b gateway, even
    # though a has no direct trunk to d.
    "d": {"prefix": ["1219"], "trunk_port_base": 45000, "peers": ["b"]},
}

# Fake trunk peers used by the test harness.
# TEST_PEER:    primary sender (connects as TRUNK_TEST)
# TEST_PEER_RX: passive receiver for audio routing verification (TRUNK_TEST_RX)
TEST_PEER = {
    "prefix": ["9"],
    "secret": "test_secret",
}

TEST_PEER_RX = {
    "prefix": ["8"],
    "secret": "test_secret_rx",
}

# Third test peer used to exercise per-link BLACKLIST_TGS / ALLOW_TGS /
# TG_MAP / PEER_ID. Kept isolated from TEST_PEER so routing tests don't
# interact with filter tests.
TEST_PEER_FILTER = {
    "prefix":        ["7"],
    "secret":        "test_secret_filter",
    "peer_id":       "filter-peer",
    "blacklist_tgs": "12345",
    "allow_tgs":     "7*,1220",
    "tg_map":        "7000:1220",
}

# Per-reflector MQTT_NAME overrides — when set, the reflector publishes
# under <TOPIC_PREFIX>/<MQTT_NAME>/... so tests can verify the new key
# without breaking the flat-topic MQTT test on reflector 'a'.
MQTT_NAMES = {
    "c": "mqname-c",
}

# Cluster TGs — forwarded to all peers regardless of prefix ownership
# 8000: no prefix match (not owned by any reflector)
# 1201: starts with prefix "120" (overlaps with reflector-a's ownership)
# 9999: starts with test peer prefix "9"
CLUSTER_TGS = [222, 999]

# Satellite test config (parent is the first reflector in REFLECTORS)
SATELLITE = {
    "id": "SAT_TEST",
    "secret": "sat_secret",
    "listen_port": 5303,
}

# Extra satellite identities used by tests/test_satellite_secrets.py.
# Ids use dashes only — the per-id charset is [A-Za-z0-9-]+ (no underscore).
# - SAT-PINNED has its own SECRET_<id>=... entry in the parent's
#   [SATELLITE] section.
# - SAT-UNPINNED has no per-id entry; it falls through to the default
#   [SATELLITE].SECRET.
# - SAT_BAD_KEY_ID is the *id* used to verify that a malformed
#   SECRET_<bad.id>=... key is ignored at startup; this satellite uses
#   the default secret too.
SATELLITE_PINNED_ID     = "SAT-PINNED"
SATELLITE_PINNED_SECRET = "secret_pinned"
SATELLITE_UNPINNED_ID   = "SAT-UNPINNED"
SATELLITE_BAD_KEY_ID    = "bad.id"
SATELLITE_BAD_KEY       = f"SECRET_{SATELLITE_BAD_KEY_ID}"
SATELLITE_BAD_VALUE     = "ignored_by_startup_validator"

# A real satellite-mode reflector — runs as a satellite of the primary
# reflector. Used to verify that satellite mode preserves features like
# MQTT publishing and the V2 client server.
SATELLITE_NODE = {
    "name":      "sat",
    "id":        "SAT_NODE",
    "port_base": 55000,
}

# Redis broker — used by reflectors flagged `redis: True`.
# Each reflector uses its own DB index to avoid pollution between tests.
REDIS = {
    "host": "redis",
    "port": 6379,
}

def redis_db_index(name: str) -> int:
    """Stable per-reflector Redis DB index derived from name order."""
    return sorted(REFLECTORS).index(name)

# MQTT test config — broker runs as a Docker service in test compose
MQTT = {
    "host": "mosquitto",
    "port": 1883,
    "username": "test",
    "password": "testpass",
}

# V2 test client credentials (added to [USERS]/[PASSWORDS] in every config)
TEST_CLIENTS = [
    {"callsign": "N0TEST", "group": "TestGroup", "password": "testpass"},
    {"callsign": "N0SEND", "group": "TestGroup", "password": "testpass"},
    {"callsign": "N0THRD", "group": "TestGroup", "password": "testpass"},
    {"callsign": "N0FOUR", "group": "TestGroup", "password": "testpass"},
    {"callsign": "N0FIVE", "group": "TestGroup", "password": "testpass"},
]

# Shared secret between each pair: sorted tuple of names → secret
# Auto-generated from the pair of reflector names for simplicity
def trunk_secret(name_a: str, name_b: str) -> str:
    pair = tuple(sorted([name_a, name_b]))
    return f"secret_{pair[0]}{pair[1]}"

def _allowed_peers(name: str) -> set:
    """Other reflector names that `name` is willing to trunk to.

    Default is full mesh (all other reflectors). A reflector can opt into
    a sparse layout by setting `peers: ["x", "y"]` in REFLECTORS — useful
    for testing gateway-style prefix routing.
    """
    me = REFLECTORS[name]
    if "peers" in me:
        return set(me["peers"])
    return {n for n in REFLECTORS if n != name}

def should_trunk(a: str, b: str) -> bool:
    """A trunk between a and b exists iff both sides allow it."""
    return b in _allowed_peers(a) and a in _allowed_peers(b)

# ---------------------------------------------------------------------------
# Helpers for prefix handling
# ---------------------------------------------------------------------------

def prefix_str(prefixes) -> str:
    """Join a prefix list into the comma-separated config format."""
    if isinstance(prefixes, str):
        return prefixes
    return ",".join(prefixes)

def prefix_list(prefixes) -> list:
    """Normalize to a list."""
    if isinstance(prefixes, str):
        return [p.strip() for p in prefixes.split(",") if p.strip()]
    return list(prefixes)

def first_prefix(prefixes) -> str:
    """Return the first prefix (used for generating test TG numbers)."""
    return prefix_list(prefixes)[0]

# ---------------------------------------------------------------------------
# Derived constants used by test_trunk.py and generate_configs.py
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Twin topology — used by E3 integration tests.
# Add TOPOLOGY=twin env var or --topology twin CLI flag to generate_configs.py
# to select this topology without touching the default above.
# ---------------------------------------------------------------------------

# 4-reflector mesh: refa (Italy), ref1+ref2 (Germany twin pair), refc (extra)
#
# Keys:
#   prefix          : list of owned prefixes
#   trunk_port_base : base for host-mapped port offsets
#   twin_of         : name of the twin partner (only present on twin pair members)
#   redis           : enable Redis config store (optional)
TWIN_REFLECTORS = {
    #  name       prefixes     port-base   notes
    # Port layout: client=base+300, trunk=base+302, twin=base+304, http=base+3080
    # Must keep http port <= 65535, so base <= ~62000.
    # Names must be lowercase (Docker image tag constraint).
    "refa": {"prefix": ["222"], "trunk_port_base": 45000},               # Italy
    "ref1": {"prefix": ["262"], "trunk_port_base": 46000, "twin_of": "ref2"},  # DE twin 1
    "ref2": {"prefix": ["262"], "trunk_port_base": 47000, "twin_of": "ref1"},  # DE twin 2
    "refc": {"prefix": ["333"], "trunk_port_base": 48000},               # extra peer
}

# Explicit trunk list for the twin topology.
# Each entry describes one logical link:
#   name          : used as section name base (TRUNK_<NAME>)
#   peers         : list of reflector names involved
#   paired        : if True, the non-pair side emits PAIRED=1 + multi-host HOST=
#   pair_members  : the subset of peers that form the twin pair (needed to split sides)
#
# For a paired trunk the rule is:
#   - non-pair side (refa): [TRUNK_IT_DE] HOST=ref1,ref2 PAIRED=1
#   - pair members (ref1, ref2): [TRUNK_IT_DE] HOST=refa (normal, no PAIRED)
TWIN_TRUNKS = [
    {
        "name":         "IT_DE",
        "peers":        ["refa", "ref1", "ref2"],
        "paired":       True,
        "pair_members": ["ref1", "ref2"],
    },
    {
        "name":         "IT_C",
        "peers":        ["refa", "refc"],
        "paired":       False,
        "pair_members": [],
    },
    {
        "name":         "DE_C",
        "peers":        ["ref1", "ref2", "refc"],
        "paired":       True,
        "pair_members": ["ref1", "ref2"],
    },
]

# Cluster TGs for the twin topology
TWIN_CLUSTER_TGS = [222000, 999]

# Which twin-topology reflector accepts satellite connections. Picking one of
# the twin pair lets tests verify that audio mirrored via the [TWIN] link is
# also forwarded out to satellites attached to the partner.
TWIN_SATELLITE_PARENT = "ref1"

# Shared secret for a trunk link (twin topology uses link name)
def twin_trunk_secret(link_name: str) -> str:
    return f"secret_{link_name.lower()}"

# ---------------------------------------------------------------------------
# Internal ports inside Docker (fixed)
# ---------------------------------------------------------------------------
INTERNAL_CLIENT_PORT = 5300
INTERNAL_TRUNK_PORT = 5302
INTERNAL_HTTP_PORT = 8080
INTERNAL_TWIN_PORT = 5304

def mapped_trunk_port(name: str) -> int:
    return REFLECTORS[name]["trunk_port_base"] + 302

def mapped_http_port(name: str) -> int:
    return REFLECTORS[name]["trunk_port_base"] + 3080

def mapped_client_port(name: str) -> int:
    return REFLECTORS[name]["trunk_port_base"] + 300

def service_name(name: str) -> str:
    return f"reflector-{name}"

def mapped_satellite_port(name: str) -> int:
    return REFLECTORS[name]["trunk_port_base"] + 303

def sat_node_service_name() -> str:
    return f"reflector-{SATELLITE_NODE['name']}"

def sat_node_parent() -> str:
    """Parent reflector that the satellite-mode node attaches to."""
    return sorted(REFLECTORS)[0]

def sat_node_mapped_client_port() -> int:
    return SATELLITE_NODE["port_base"] + 300

def sat_node_mapped_http_port() -> int:
    return SATELLITE_NODE["port_base"] + 3080

def trunk_section_name(name_a: str, name_b: str = "") -> str:
    """Shared trunk section name for a link between two reflectors.

    Both sides must use the same section name. Convention: sorted pair.
    If only one name given (legacy), returns TRUNK_<NAME> for test harness use.
    """
    if not name_b:
        return f"TRUNK_{name_a.upper()}"
    pair = tuple(sorted([name_a, name_b]))
    return f"TRUNK_{pair[0].upper()}_{pair[1].upper()}"

# ---------------------------------------------------------------------------
# Twin topology helpers
# ---------------------------------------------------------------------------

def twin_mapped_trunk_port(name: str) -> int:
    return TWIN_REFLECTORS[name]["trunk_port_base"] + 302

def twin_mapped_http_port(name: str) -> int:
    return TWIN_REFLECTORS[name]["trunk_port_base"] + 3080

def twin_mapped_client_port(name: str) -> int:
    return TWIN_REFLECTORS[name]["trunk_port_base"] + 300

def twin_mapped_twin_port(name: str) -> int:
    """Host-mapped port for the [TWIN] listen port."""
    return TWIN_REFLECTORS[name]["trunk_port_base"] + 304

def twin_mapped_satellite_port(name: str) -> int:
    """Host-mapped port for the [SATELLITE] listen port in twin topology."""
    return TWIN_REFLECTORS[name]["trunk_port_base"] + 303

def twin_trunks_for(name: str) -> list:
    """Return all TWIN_TRUNKS entries that involve this reflector."""
    return [t for t in TWIN_TRUNKS if name in t["peers"]]


# ---------------------------------------------------------------------------
# Routable-prefix chain (isolated topology, used by test_routable.py only)
#
#   leaf  222100  --trunk-->  natlit 222  --trunk-->  natlde 262  --trunk-->  far 263
#
# `263` is a SIBLING prefix to 222/262 (not nested), so it is unreachable
# from leaf without explicit routable-prefix declarations.
#
# Forward path (leaf → far):
#   leaf uses ROUTABLE_PREFIXES=* toward natlit — default-route all non-local
#   TGs up the only uplink.
#   natlit uses ROUTABLE_PREFIXES=263 toward natlde — transits 263xx onward.
#   natlde→far is native: far owns 263, so no routable entry is needed.
#
# Return path (far → leaf):
#   far→natlde is native (far originates, natlde accepts as trunk owner relay).
#   natlde uses ROUTABLE_PREFIXES=263 toward natlit — transits 263xx back up.
#     (This is the return-path hop; the entry points upstream, not downstream.)
#   natlit→leaf final hop is carried by PEER-INTEREST: leaf's ROUTABLE_PREFIXES=*
#   caused it to advertise interest in 263xx up to natlit via MsgPeerTgInterest,
#   so natlit forwards via isPeerInterestedTG — no routable entry on natlit
#   toward leaf is needed or correct.
#   leaf ACCEPTS the return audio because its uplink has the `*` wildcard
#   (matchesRoutable), not because leaf has a routable entry pointing at itself.
#
# blacklist on leaf's uplink vetoes TG 26307 exactly (test_02) while leaving
# TG 26305 (test_01) unaffected — the two tests use distinct TG numbers.
# ---------------------------------------------------------------------------
ROUTABLE_REFLECTORS = {
    # name    prefix        trunk_port_base  peers       routable (per-peer additions)
    "leaf":   {"prefix": ["222100"], "trunk_port_base": 51000,
               "peers": ["natlit"], "routable": {"natlit": ["*"]},
               "blacklist": {"natlit": "26307"}},
    "natlit": {"prefix": ["222"],  "trunk_port_base": 52000,
               "peers": ["leaf", "natlde"], "routable": {"natlde": ["263"]}},
    # return-path hop: ROUTABLE_PREFIXES=263 toward natlit transits 263xx back
    # up the chain (far→natlde native; natlit→leaf via peer-interest, not routable)
    "natlde": {"prefix": ["262"],  "trunk_port_base": 53000,
               "peers": ["natlit", "far"], "routable": {"natlit": ["263"]}},
    "far":    {"prefix": ["263"],  "trunk_port_base": 54000,
               "peers": ["natlde"]},
}


# ---------------------------------------------------------------------------
# Routable topology helpers
# ---------------------------------------------------------------------------

def routable_mapped_client_port(name: str) -> int:
    return ROUTABLE_REFLECTORS[name]["trunk_port_base"] + 300


def routable_mapped_trunk_port(name: str) -> int:
    return ROUTABLE_REFLECTORS[name]["trunk_port_base"] + 302


def routable_mapped_http_port(name: str) -> int:
    return ROUTABLE_REFLECTORS[name]["trunk_port_base"] + 3080


def routable_trunk_secret(name_a: str, name_b: str) -> str:
    """Shared secret for a routable-topology link (sorted pair)."""
    pair = tuple(sorted([name_a, name_b]))
    return f"secret_routable_{pair[0]}_{pair[1]}"


# ---------------------------------------------------------------------------
# Link-loss topology (isolated, used by test_link_loss.py only)
#
# One real reflector. Every trunk peer is faked by the `harness` container,
# which also accepts the reflector's OUTBOUND connections, so a test can drop
# each direction on its own. Each scenario has its own trunk section and
# prefix, so state left behind by one test cannot affect another.
#
# port set  : the reflector dials the harness on that port
# port None : outbound goes to an unroutable address (inbound-only link)
# ---------------------------------------------------------------------------
LINKLOSS_NAME = "linkloss"
LINKLOSS_LOCAL_PREFIX = "50"
LINKLOSS_HARNESS_HOSTS = ["harness-1", "harness-2"]
LINKLOSS_TRUNKS = {
    "TRUNK_CTL_IN":     {"prefix": "61", "port": None, "paired": False},
    "TRUNK_OUT":        {"prefix": "62", "port": 6002, "paired": False},
    "TRUNK_PAIR_OUT":   {"prefix": "63", "port": 6003, "paired": True},
    "TRUNK_PAIR_IN":    {"prefix": "64", "port": None, "paired": True},
    "TRUNK_BOTH":       {"prefix": "65", "port": 6005, "paired": False},
    "TRUNK_CTL_SILENT": {"prefix": "66", "port": None, "paired": False},
    "TRUNK_PAIR_SILENT": {"prefix": "67", "port": None, "paired": True},
    "TRUNK_OUT_SILENT": {"prefix": "68", "port": 6008, "paired": False},
    "TRUNK_PAIR_OUT_SILENT": {"prefix": "69", "port": 6009, "paired": True},
    "TRUNK_PAIR_OUT_HALF": {"prefix": "70", "port": 6010, "paired": True},
    "TRUNK_PAIR_IN_HALF": {"prefix": "71", "port": None, "paired": True},
    "TRUNK_PAIR_CTL_HALF": {"prefix": "72", "port": 6012, "paired": True},
    "TRUNK_PAIR_CTL_MOVED": {"prefix": "73", "port": 6013, "paired": True},
    # Mesh relay: SRC talks on a TG this reflector owns, DST listens.
    "TRUNK_MESH_SRC":   {"prefix": "74", "port": None, "paired": False},
    "TRUNK_MESH_DST":   {"prefix": "75", "port": None, "paired": False},
    "TRUNK_MESH_PAIR_SRC": {"prefix": "76", "port": None, "paired": True},
}


def linkloss_secret(section: str) -> str:
    return f"secret_{section.lower()}"
