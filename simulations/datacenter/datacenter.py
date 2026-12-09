"""Datacenter physical model: power, network, storage.

Power topology (one node per rack, so each rack is a failure domain):

    utility grid ──┐
                   ├─ site bus ──┬─ rack PDU 0 ── UPS 0 ── node n1
    generator ─────┘             ├─ rack PDU 1 ── UPS 1 ── node n2
                                 └─ rack PDU 2 ── UPS 2 ── node n3

Mapping onto SynodEnergySpec:

    regime  "Good"  <=> the site bus is live (utility up OR generator running)
    energy  "High"  <=> node is fed by its PDU from a live bus
            "Low"   <=> node is running on its rack UPS battery
            "Off"   <=> UPS battery exhausted; node is dark

Every power transition is applied in one engine callback, regime first and
then nodes. So EnterGood always comes before the EnergyUp steps it enables,
which the spec's EnergyUp guard (regime = "Good") requires.
"""
from dataclasses import dataclass, field, replace

HIGH, LOW, OFF = "High", "Low", "Off"
CORRUPT = object()          # checksummed record that failed verification
_MISSING = object()


@dataclass(frozen=True)
class Profile:
    name: str
    duration: float                 # simulated seconds
    n_nodes: int = 3
    # utility grid
    utility_mtbf: float = 900.0     # mean seconds between utility outages
    utility_mttr: float = 60.0      # median outage length
    utility_sigma: float = 0.8
    # generator
    has_generator: bool = True
    gen_start_delay: float = 12.0
    gen_fail_p: float = 0.05        # P(generator fails to start for an outage)
    # rack UPS / PDU
    ups_runtime: float = 300.0      # seconds of battery at full charge
    ups_jitter: float = 0.3         # per-rack battery health spread (+-30%)
    ups_recharge: float = 1800.0    # seconds to go from empty to full
    pdu_mtbf: float = 3600.0        # per rack
    pdu_mttr: float = 120.0
    boot_time: float = 45.0         # Off -> Low (POST + OS + process start)
    settle_time: float = 2.0        # Low -> High after power is back
    # network (seconds)
    net_median: float = 0.0004
    net_sigma: float = 0.5
    # storage
    fsync_latency: float = 0.002
    p_torn_low: float = 0.0         # P(a persist attempted at Low is torn)
    checksum: bool = True           # torn write detected (CORRUPT) vs silent
    p_plp_ok: float = 0.9           # P(emergency persist lands), 'plp-lossy' only
    writeback: float = 5.0          # page-cache writeback period ('volatile')
    # workload
    cmd_rate: float = 5.0           # client commands / second
    contention: float = 0.15        # P(two clients race for the same Synod slot)
    stale_p: float = 0.2            # P(the losing client misses the decision...)
    stale_window: float = 120.0     # ...and keeps re-proposing for this long
    # energy accounting (nominal, for relative comparison only)
    e_fsync_mj: float = 5.0
    e_msg_mj: float = 0.2

    def with_(self, **kw):
        return replace(self, **kw)


# Two operating points. Time is compressed: failure rates are far higher than
# a real site so that an hour of simulated time exercises many outages.
HYPERSCALE = Profile(
    name="hyperscale",
    duration=3600.0,
    utility_mtbf=900.0, utility_mttr=90.0,
    has_generator=True, gen_fail_p=0.10,
    ups_runtime=240.0, pdu_mtbf=2400.0,
)

EDGE = Profile(
    name="edge",
    duration=3600.0,
    utility_mtbf=240.0, utility_mttr=90.0, utility_sigma=1.0,
    has_generator=False,
    ups_runtime=60.0, ups_jitter=0.5, ups_recharge=600.0,
    pdu_mtbf=1800.0, pdu_mttr=60.0, boot_time=30.0,
    net_median=0.002, net_sigma=0.7,
    fsync_latency=0.008,            # consumer-grade flash without PLP caps
)

# Fault-injection variants of the edge site: writes issued while on battery
# can tear. With checksums the torn record is detected and dropped; without,
# it reads back as plausible garbage.
EDGE_TORN = EDGE.with_(name="edge-torn", p_torn_low=0.01, checksum=True)
EDGE_SILENT = EDGE.with_(name="edge-silent", p_torn_low=0.01, checksum=False)

PROFILES = {p.name: p for p in (HYPERSCALE, EDGE, EDGE_TORN, EDGE_SILENT)}


@dataclass
class Stats:
    msgs: int = 0
    fsyncs: int = 0
    emergency_flushes: int = 0
    plp_failures: int = 0
    torn_detected: int = 0
    torn_silent: int = 0
    utility_outages: int = 0
    gen_failures: int = 0
    pdu_trips: int = 0
    node_offs: int = 0
    full_blackouts: int = 0
    records_written: int = 0        # records persisted to disk (wear)
    final_save_records: int = 0     # records written by successful battery-out saves
    final_save_max: int = 0         # largest single battery-out save
    lost_at_off: int = 0            # unsaved records dropped when a node went dark


# --------------------------------------------------------------------------
# Power
# --------------------------------------------------------------------------
class Power:
    def __init__(self, sim, prof, stats):
        self.sim, self.prof, self.stats = sim, prof, stats
        self.rnd = sim.fork("power")      # failure schedule independent of protocol
        n = prof.n_nodes
        self.utility_up = True
        self.gen_running = False
        self.pdu_ok = [True] * n
        self.energy = [HIGH] * n
        self.cap = [prof.ups_runtime * self.rnd.uniform(1 - prof.ups_jitter, 1 + prof.ups_jitter)
                    for _ in range(n)]
        self._bat = list(self.cap)          # battery seconds at _bat_t
        self._bat_t = [0.0] * n
        self._token = [0] * n               # invalidates stale per-node timers
        self.regime = "Good"
        self.listeners = []                 # fn(kind, node, old, new)
        sim.at(self.rnd.exp(prof.utility_mtbf), self._utility_fail)
        for r in range(n):
            sim.at(self.rnd.exp(prof.pdu_mtbf), self._pdu_fail, r)

    # battery bookkeeping (lazy integration) -------------------------------
    def battery(self, n):
        dt = self.sim.now - self._bat_t[n]
        b = self._bat[n]
        if self.energy[n] == LOW and not self._fed(n):
            b -= dt
        elif self._fed(n):
            b += dt * self.cap[n] / self.prof.ups_recharge
        return max(0.0, min(self.cap[n], b))

    def _sync_battery(self, n):
        self._bat[n] = self.battery(n)
        self._bat_t[n] = self.sim.now

    def _bus_live(self):
        return self.utility_up or self.gen_running

    def _fed(self, n):
        return self.pdu_ok[n] and self._bus_live()

    def _emit(self, kind, node, old, new):
        for fn in self.listeners:
            fn(kind, node, old, new)

    # site-level events ----------------------------------------------------
    def _sync_all(self):
        # Integrate every battery up to now under the *current* feed state,
        # before an event changes who is fed.
        for n in range(self.prof.n_nodes):
            self._sync_battery(n)

    def _utility_fail(self):
        self._sync_all()
        self.stats.utility_outages += 1
        self.utility_up = False
        self._emit("utility", None, True, False)
        if self.prof.has_generator:
            if self.rnd.chance(self.prof.gen_fail_p):
                self.stats.gen_failures += 1
            else:
                self.sim.at(self.prof.gen_start_delay, self._gen_start)
        self._reconcile()
        self.sim.at(self.rnd.lognorm(self.prof.utility_mttr, self.prof.utility_sigma),
                    self._utility_restore)

    def _utility_restore(self):
        self._sync_all()
        self.utility_up = True
        self.gen_running = False
        self._emit("utility", None, False, True)
        self._reconcile()
        self.sim.at(self.rnd.exp(self.prof.utility_mtbf), self._utility_fail)

    def _gen_start(self):
        if not self.utility_up:
            self._sync_all()
            self.gen_running = True
            self._reconcile()

    def _pdu_fail(self, r):
        self._sync_all()
        self.stats.pdu_trips += 1
        self.pdu_ok[r] = False
        self._reconcile()
        self.sim.at(self.rnd.lognorm(self.prof.pdu_mttr, 0.6), self._pdu_restore, r)

    def _pdu_restore(self, r):
        self._sync_all()
        self.pdu_ok[r] = True
        self._reconcile()
        self.sim.at(self.rnd.exp(self.prof.pdu_mtbf), self._pdu_fail, r)

    # node-level transitions -----------------------------------------------
    def _reconcile(self):
        new_regime = "Good" if self._bus_live() else "Bad"
        if new_regime != self.regime:
            old, self.regime = self.regime, new_regime
            self._emit("regime", None, old, new_regime)
        for n in range(self.prof.n_nodes):
            fed = self._fed(n)
            if self.energy[n] == HIGH and not fed:
                self._set(n, LOW)
                self._arm_depletion(n)
            elif self.energy[n] == LOW and fed:
                self._token[n] += 1               # cancel depletion
                tok = self._token[n]
                self.sim.at(self.prof.settle_time, self._settle, n, tok)
            elif self.energy[n] == OFF and fed:
                self._token[n] += 1
                tok = self._token[n]
                self.sim.at(self.prof.boot_time, self._boot, n, tok)

    def _arm_depletion(self, n):
        self._token[n] += 1
        tok = self._token[n]
        self.sim.at(self.battery(n), self._deplete, n, tok)

    def _deplete(self, n, tok):
        if tok != self._token[n] or self.energy[n] != LOW or self._fed(n):
            return
        self._sync_battery(n)
        self.stats.node_offs += 1
        self._set(n, OFF)
        if all(e == OFF for e in self.energy):
            self.stats.full_blackouts += 1

    def _settle(self, n, tok):
        if tok != self._token[n] or self.energy[n] != LOW:
            return
        if self._fed(n):
            self._set(n, HIGH)
        else:
            self._arm_depletion(n)

    def _boot(self, n, tok):
        if tok != self._token[n] or self.energy[n] != OFF:
            return
        if not self._fed(n):
            return
        self._set(n, LOW)                        # EnergyUp: Off -> Low
        self._token[n] += 1
        tok = self._token[n]
        self.sim.at(self.prof.settle_time, self._settle, n, tok)

    def _set(self, n, new):
        self._sync_battery(n)
        old, self.energy[n] = self.energy[n], new
        self._emit("energy", n, old, new)


# --------------------------------------------------------------------------
# Network
# --------------------------------------------------------------------------
class Network:
    """Datagram network. Drops messages to/from dark nodes."""

    def __init__(self, sim, prof, power, stats):
        self.sim, self.prof, self.power, self.stats = sim, prof, power, stats
        self.handlers = {}

    def latency(self):
        return self.sim.lognorm(self.prof.net_median, self.prof.net_sigma)

    def send(self, src, dst, msg, extra_delay=0.0):
        if src is not None and self.power.energy[src] == OFF:
            return
        self.stats.msgs += 1
        delay = extra_delay + (0.0 if src == dst else self.latency())
        self.sim.at(delay, self._deliver, dst, msg)

    def _deliver(self, dst, msg):
        if self.power.energy[dst] == OFF:
            return
        self.handlers[dst](msg)


# --------------------------------------------------------------------------
# Storage with persistence policies
# --------------------------------------------------------------------------
POLICIES = ("sync", "volatile", "plp", "plp-lossy")


class Storage:
    """Per-node key/value store with a volatile cache in front of a disk.

    sync       write-through + fsync before the caller may reply
               (the Raft/Paxos textbook assumption)
    volatile   page-cache only; a background writeback every `writeback`
               seconds. Power loss discards everything not yet written back.
    plp        no fsync on the hot path. Energy-aware: a voluntary flush when
               the node drops to UPS (spec: Flush), and an atomic emergency
               persist at Low->Off (spec: EnergyStep's Off branch), assumed
               to always land.
    plp-lossy  as plp, but the emergency persist lands only with p_plp_ok.

    A persist attempted while the node is at Low can tear with p_torn_low.
    With checksums the record reads back as CORRUPT (and is dropped);
    without checksums `garble(key, value)` decides what bytes come back.
    """

    def __init__(self, sim, prof, policy, power, node, stats, garble):
        self.sim, self.prof, self.policy = sim, prof, policy
        self.power, self.node, self.stats, self.garble = power, node, stats, garble
        self.mem = {}
        self.disk = {}
        self.on_write = lambda: None      # observers (trace recorder) after background writes
        if policy == "volatile":
            sim.at(sim.uniform(0, prof.writeback), self._writeback)

    @property
    def p_plp_ok(self):
        return 1.0 if self.policy == "plp" else self.prof.p_plp_ok

    def put(self, key, value):
        """Returns the delay the caller must wait before acting on durability."""
        self.mem[key] = value
        if self.policy == "sync":
            self._persist(key, value)
            self.stats.fsyncs += 1
            return self.prof.fsync_latency
        return 0.0

    def put_many(self, items):
        """Batch write, one fsync for the whole batch under 'sync'."""
        for k, v in items:
            self.mem[k] = v
        if self.policy == "sync" and items:
            for k, v in items:
                self._persist(k, v)
            self.stats.fsyncs += 1
            return self.prof.fsync_latency
        return 0.0

    def delete(self, key):
        self.mem.pop(key, None)
        if self.policy == "sync":
            self.disk.pop(key, None)

    def _persist(self, key, value, atomic=False):
        if not atomic and self.power.energy[self.node] == LOW \
                and self.sim.chance(self.prof.p_torn_low):
            if self.prof.checksum:
                self.stats.torn_detected += 1
                self.disk[key] = CORRUPT
            else:
                self.stats.torn_silent += 1
                self.disk[key] = self.garble(key, value)
            return
        self.disk[key] = value
        self.stats.records_written += 1

    def flush(self, atomic=False):
        dirty = [(k, v) for k, v in self.mem.items() if self.disk.get(k, _MISSING) != v]
        for k in [k for k in self.disk if k not in self.mem]:
            del self.disk[k]
        for k, v in dirty:
            self._persist(k, v, atomic)
        self.stats.fsyncs += 1
        return bool(dirty)

    def _writeback(self):
        if self.power.energy[self.node] != OFF:
            self.flush()
            self.on_write()
        self.sim.at(self.prof.writeback, self._writeback)

    def on_low(self):
        """Node just dropped to UPS power. Returns True if a Flush happened."""
        if self.policy in ("plp", "plp-lossy"):
            self.flush()
            return True
        return False

    def unsaved(self):
        """Records that differ between memory and disk (what power loss would cost)."""
        return (sum(1 for k, v in self.mem.items() if self.disk.get(k, _MISSING) != v)
                + sum(1 for k in self.disk if k not in self.mem))

    def on_off(self):
        """Power is gone. Same atomic step as the crash itself."""
        n = self.unsaved()
        saved = False
        if self.policy in ("plp", "plp-lossy"):
            self.stats.emergency_flushes += 1
            if self.sim.chance(self.p_plp_ok):
                self.flush(atomic=True)
                saved = True
                self.stats.final_save_records += n
                self.stats.final_save_max = max(self.stats.final_save_max, n)
            else:
                self.stats.plp_failures += 1
        if not saved:
            self.stats.lost_at_off += n
        self.mem = {}

    def recover(self):
        """Disk contents after boot, CORRUPT records already resolved to absent."""
        self.mem = {k: v for k, v in self.disk.items() if v is not CORRUPT}
        return dict(self.mem)

    def raw(self, key, default=None):
        return self.disk.get(key, default)


@dataclass
class Cluster:
    sim: object
    prof: Profile
    policy: str
    stats: Stats
    power: Power
    net: Network
    nodes: list = field(default_factory=list)


def build(sim, prof, policy):
    stats = Stats()
    power = Power(sim, prof, stats)
    net = Network(sim, prof, power, stats)
    return Cluster(sim, prof, policy, stats, power, net)
