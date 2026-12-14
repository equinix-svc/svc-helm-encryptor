#!/usr/bin/env python3
"""qkd-exchange - fetch keys from an ETSI GS QKD 014 KME and hand them to IPsec, MACsec and SSH consumers.

  exchange.py run  -c /etc/qkd/config.json     the appliance exchange (KME client + peer API + appliers)
  exchange.py sim  --port 8443                 a throw-away KME simulator for tests (NOT secure, in-memory)

ETSI 014 roles: the *master* SAE calls enc_keys(slave_SAE_ID) and gets {key_ID, key}; it tells the slave SAE the
key_ID in-band (here: the peer API); the *slave* SAE calls dec_keys(master_SAE_ID, key_ID). Keys are never logged.
Rotation is two-phase so both ends switch together: stage (slave fetches and holds) -> commit (both apply).
Stdlib only, plus `cryptography` for the ssh consumer.
"""
import argparse, socketserver, base64, hashlib, hmac, json, logging, os, re, socket, ssl, sys, tempfile, threading, time, uuid
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("qkd-exchange")


# ---------------------------------------------------------------- ETSI 014 client
class KME:
    def __init__(self, cfg):
        self.base = cfg["url"].rstrip("/")
        self.ctx = None
        if self.base.startswith("https"):
            self.ctx = ssl.create_default_context(cafile=cfg.get("ca"))
            if cfg.get("cert"):
                self.ctx.load_cert_chain(cfg["cert"], cfg["key"])
            if cfg.get("insecure"):
                self.ctx.check_hostname = False
                self.ctx.verify_mode = ssl.CERT_NONE

    def _get(self, path, **q):
        url = self.base + path + ("?" + urllib.parse.urlencode(q, doseq=True) if q else "")
        with urllib.request.urlopen(urllib.request.Request(url), context=self.ctx, timeout=15) as r:
            return json.load(r)

    def status(self, slave):
        return self._get("/api/v1/keys/%s/status" % slave)

    def enc_keys(self, slave, size=256, number=1):
        return self._get("/api/v1/keys/%s/enc_keys" % slave, number=number, size=size)["keys"]

    def dec_keys(self, master, key_ids):
        return self._get("/api/v1/keys/%s/dec_keys" % master, key_ID=key_ids)["keys"]


# ---------------------------------------------------------------- appliers (consumers of a key)
def atomic_write(path, data, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def apply_ipsec(c, key, key_id, extra):
    """RFC 8784 post-quantum preshared key for strongSwan. Takes effect on the next IKE_AUTH (reauth)."""
    ppk_id = "qkd-" + c["name"]
    conf = "secrets {\n  ppk-%s {\n    id = %s\n    secret = 0x%s\n  }\n}\n" % (c["name"], ppk_id, key.hex())
    atomic_write(os.path.join(c.get("dir", "/swanctl/conf.d"), "10-ppk-%s.conf" % c["name"]), conf)


def macsec_iface():
    """MACSEC_IFACE from the macsec container's settings (empty: MACsec is not configured on this node)."""
    try:
        for line in open("/etc/macsec/macsec.env"):
            if line.startswith("MACSEC_IFACE="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def local_mac():
    nic = macsec_iface()
    try:
        return open("/sys/class/net/%s/address" % nic).read().strip() if nic else None
    except OSError:
        return None


def apply_macsec(c, key, key_id, extra):
    """MACsec with static keys, no MKA: the QKD key is the SAK itself and the key_ID (a UUID, 16 bytes) its identifier.
    Writes shell variables for the macsec container: the key, its id, the association number (each new key goes on the next
    of the four SAs) and the MAC address of the peer's NIC."""
    if len(key) not in (16, 32):
        raise ValueError("MACsec key must be 128 or 256 bits, got %d" % (8 * len(key)))
    peer = (extra.get("peer_mac") if c["role"] == "master" else extra.get("mac")) or ""
    if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", peer):
        peer = ""
    kid = str(key_id).replace("-", "")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", kid):     # key.env is sourced by a shell and key_ID comes from the KME: UUIDs only
        raise ValueError("MACsec key_ID is not a UUID")
    conf = ("KEY=%s\nKEY_ID=%s\nAN=%d\nCIPHER=%s\nPEER_MAC=%s\n"
            % (key.hex(), kid, int(extra.get("an", 0)) % 4, "gcm-aes-256" if len(key) == 32 else "gcm-aes-128", peer))
    atomic_write(os.path.join(c.get("dir", "/macsec"), "key.env"), conf)


def _ssh_pub(priv):
    from cryptography.hazmat.primitives import serialization as s
    return priv.public_key().public_bytes(s.Encoding.OpenSSH, s.PublicFormat.OpenSSH).decode()


def make_ssh_extra(c, key):
    """Master only: new Ed25519 pair whose seed mixes the QKD key with local randomness; pubkey is HMAC'd with the QKD key."""
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import hashes
    seed = HKDF(hashes.SHA256(), 32, salt=os.urandom(32), info=b"qkd-ssh-seed").derive(key + os.urandom(32))
    priv = Ed25519PrivateKey.from_private_bytes(seed)
    pem = priv.private_bytes(s.Encoding.PEM, s.PrivateFormat.OpenSSH, s.NoEncryption())
    pub = _ssh_pub(priv)
    d = os.path.join(c.get("dir", "/ssh"), c["name"])
    atomic_write(os.path.join(d, "id_ed25519"), pem)
    atomic_write(os.path.join(d, "id_ed25519.pub"), pub + "\n", 0o644)
    return {"pub": pub, "mac": hmac.new(key, pub.encode(), hashlib.sha256).hexdigest()}


def apply_ssh_slave(c, key, key_id, extra):
    pub = extra["pub"]
    if not hmac.compare_digest(extra["mac"], hmac.new(key, pub.encode(), hashlib.sha256).hexdigest()):
        raise ValueError("ssh public key failed QKD-key authentication")
    atomic_write(os.path.join(c.get("dir", "/ssh"), c["name"], "authorized_keys"), pub + "\n", 0o644)


APPLY = {"ipsec": apply_ipsec, "macsec": apply_macsec}


def apply(c, key, key_id, extra):
    if c["type"] == "ssh":
        if c["role"] == "slave":
            apply_ssh_slave(c, key, key_id, extra)
    else:
        APPLY[c["type"]](c, key, key_id, extra)


# ---------------------------------------------------------------- exchange
class Exchange:
    def __init__(self, cfg):
        self.cfg = cfg
        self.kme = KME(cfg["kme"])
        self.cons = {c["name"]: c for c in cfg["consumers"]}
        self.staged = {}   # (name, seq) -> (key, key_id)
        self.state = {n: {"seq": 0, "last_ok": None, "last_error": None} for n in self.cons}
        self.lock = threading.Lock()
        self.wake = {n: threading.Event() for n in self.cons}
        self.kme_ms = None                       # TCP connect time to this site's KME, refreshed in the background
        lp = cfg.get("laptop")                   # lab: a simulated laptop in LOCAL_TS that talks to the one behind the peer
        self.laptop = dict(lp, ms=None, ok=False, sent=0, answered=0) if lp else None

    def start_probes(self):
        """Measure the KME in the background so the status calls never wait for it."""
        u = urllib.parse.urlparse(self.cfg["kme"]["url"])
        host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)

        def loop():
            while True:
                self.kme_ms = tcp_latency_ms(host, port)
                time.sleep(5)
        threading.Thread(target=loop, daemon=True).start()
        if self.laptop:
            threading.Thread(target=self.laptop_echo, daemon=True).start()
            threading.Thread(target=self.laptop_probe, daemon=True).start()

    def laptop_echo(self):
        """The simulated laptop: an echo service on its address, which lives on a dummy interface of this node."""
        class H(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline(64)
                if line:
                    self.wfile.write(line)
        socketserver.ThreadingTCPServer.allow_reuse_address = True
        while True:
            try:
                srv = socketserver.ThreadingTCPServer((self.laptop["addr"], self.laptop.get("port", 7)), H)
                break
            except OSError as e:
                log.error("laptop: cannot listen on %s (%s); retrying in 15 s", self.laptop["addr"], e)
                time.sleep(15)
        srv.daemon_threads = True
        srv.serve_forever()

    def laptop_probe(self):
        """Every 5 s: a few exchanges from this laptop's address to the peer laptop. Source and destination are inside the
        protected subnets, so they only get through when the tunnel encrypts them."""
        lp = self.laptop
        while True:
            vals = []
            for _ in range(3):
                t0 = time.perf_counter()
                try:
                    with socket.create_connection((lp["peer"], lp.get("port", 7)), timeout=2, source_address=(lp["addr"], 0)) as c:
                        c.sendall(b"hello\n")
                        if c.recv(16).startswith(b"hello"):
                            vals.append((time.perf_counter() - t0) * 1000)
                except OSError:
                    pass
            lp.update(sent=lp["sent"] + 3, answered=lp["answered"] + len(vals), ok=bool(vals),
                      ms=round(sorted(vals)[len(vals) // 2], 1) if vals else None, last=time.time())
            time.sleep(5)

    # master side
    def rotate(self, c):
        name, peer = c["name"], c["peer_sae"]
        seq = self.state[name]["seq"] + 1
        k = self.kme.enc_keys(peer, size=c.get("key_size", 256))[0]
        key, key_id = base64.b64decode(k["key"]), k["key_ID"]
        extra = make_ssh_extra(c, key) if c["type"] == "ssh" else {}
        if c["type"] == "macsec":
            extra = {"mac": local_mac(), "an": seq % 4}
        self.peer_post("/v1/stage", {"consumer": name, "seq": seq, "key_id": key_id})
        self.peer_post("/v1/commit", {"consumer": name, "seq": seq, "extra": extra})
        if c["type"] == "macsec":              # the slave's NIC address, for the receive side of the master
            try:
                extra = dict(extra, peer_mac=self.peer_get("/v1/status").get("macsec_mac"))
            except Exception:  # noqa: BLE001 - not fatal: the container waits for it
                pass
        apply(c, key, key_id, extra)
        self.state[name].update(seq=seq, last_ok=time.time(), last_error=None, key_id=key_id)
        log.info("%s: rotated seq=%d key_id=%s", name, seq, key_id)

    def peer_post(self, path, body):
        req = urllib.request.Request(self.cfg["peer"]["url"].rstrip("/") + path, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, context=self.peer_ctx(), timeout=30) as r:
            if r.status != 200:
                raise RuntimeError("peer %s -> %s" % (path, r.status))

    def peer_get(self, path, timeout=3):
        req = urllib.request.Request(self.cfg["peer"]["url"].rstrip("/") + path)
        with urllib.request.urlopen(req, context=self.peer_ctx(), timeout=timeout) as r:
            return json.load(r)

    def peer_ctx(self):
        """TLS context for the peer API, built once (loading the CA store on every call made the process grow); none for http."""
        p = self.cfg["peer"]
        if not p["url"].startswith("https"):
            return None
        if getattr(self, "_peer_ctx", None) is None:
            ctx = ssl.create_default_context(cafile=p.get("ca"))
            if p.get("cert"):
                ctx.load_cert_chain(p["cert"], p["key"])
            self._peer_ctx = ctx
        return self._peer_ctx

    def master_loop(self, c):
        while True:
            wait = c.get("interval", 3600)
            try:
                self.rotate(c)
            except Exception as e:  # noqa: BLE001 - keep the loop alive, retry sooner
                self.state[c["name"]]["last_error"] = "%s: %s" % (type(e).__name__, e)
                log.error("%s: rotation failed: %s", c["name"], e)
                wait = c.get("retry", 30)
            deadline = time.time() + wait
            while time.time() < deadline:
                if self.wake[c["name"]].wait(min(15, max(0.0, deadline - time.time()))):
                    self.wake[c["name"]].clear()  # "Rotate now" (console) skips the wait
                    break
                if self.peer_lost_key(c):         # the slave restarted: its keys live in memory only, so send new ones now
                    log.warning("%s: the slave lost its key (restart?), rotating now", c["name"])
                    break

    def peer_lost_key(self, c):
        """True when the slave reports an older sequence than ours (its pod restarted and its in-memory key is gone)."""
        mine = self.state[c["name"]]["seq"]
        if not mine:
            return False
        try:
            theirs = self.peer_get("/v1/status", timeout=3)["consumers"][c["name"]]["seq"]
        except Exception:  # noqa: BLE001 - peer down: the rotation itself reports that
            return False
        return theirs < mine

    # slave side (called by the peer API)
    def on_stage(self, b):
        c = self.cons[b["consumer"]]
        if c["role"] != "slave":
            raise ValueError("not a slave consumer")
        k = self.kme.dec_keys(c["peer_sae"], [b["key_id"]])[0]
        with self.lock:
            self.staged[(c["name"], b["seq"])] = (base64.b64decode(k["key"]), k["key_ID"])

    def on_commit(self, b):
        c = self.cons[b["consumer"]]
        with self.lock:
            key, key_id = self.staged.pop((c["name"], b["seq"]))
        apply(c, key, key_id, b.get("extra", {}))
        self.state[c["name"]].update(seq=b["seq"], last_ok=time.time(), last_error=None, key_id=key_id)
        log.info("%s: applied seq=%d key_id=%s", c["name"], b["seq"], key_id)

    def status(self):
        return {"sae_id": self.cfg["sae_id"], "kme": self.cfg["kme"]["url"], "addr": self.cfg["peer"].get("bind"), "macsec_mac": local_mac(), "kme_ms": self.kme_ms, "kme_sim": bool(self.cfg["kme"].get("sim")), "laptop": self.laptop, "consumers": self.state}


def make_server(addr, port, handler, what):
    """Listen on addr:port. If the address does not exist yet (an interface still coming up), keep trying instead of
    stopping the whole process: the other services of the appliance keep running meanwhile."""
    while True:
        try:
            return ThreadingHTTPServer((addr, port), handler)
        except OSError as e:
            log.error("%s: cannot listen on %s:%s (%s); retrying in 15 s", what, addr, port, e)
            time.sleep(15)


def serve_peer(ex):
    cfg = ex.cfg["peer"]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

        def do_GET(self):
            self._send(200, ex.status() if self.path == "/v1/status" else {"ok": True})

        def do_POST(self):
            try:
                b = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                {"/v1/stage": ex.on_stage, "/v1/commit": ex.on_commit}[self.path](b)
                self._send(200, {"ok": True})
            except Exception as e:  # noqa: BLE001
                log.error("peer %s failed: %s", self.path, e)
                self._send(400, {"error": str(e)})

    srv = make_server(cfg.get("bind", "0.0.0.0"), cfg.get("listen", 8444), H, "peer API")
    if cfg.get("cert"):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cfg["cert"], cfg["key"])
        ctx.load_verify_locations(cfg["ca"])
        ctx.verify_mode = ssl.CERT_REQUIRED          # mutual TLS: only the peer appliance may stage/commit keys
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    srv.serve_forever()


# ---------------------------------------------------------------- console (master only): status API + web page
def read_state(path, max_age=40):
    try:
        if time.time() - os.path.getmtime(path) > max_age:
            return None
        return open(path).read()
    except OSError:
        return None


def parse_ipsec(txt):
    """swanctl --list-sas text (written by the strongswan container) -> {state, age_s, children}."""
    if txt is None:
        return {"state": "unknown"}
    if "ESTABLISHED" not in txt:
        return {"state": "down", "children": 0}
    m = re.search(r"established (\d+)s ago", txt)
    out = {"state": "established", "age_s": int(m.group(1)) if m else None, "children": txt.count("INSTALLED")}
    for d in ("in", "out"):                                   # ESP counters of the child SAs: proof that traffic is encrypted
        c = re.findall(r"^\s+%s\s+\w+,\s+(\d+) bytes,\s+(\d+) packets" % d, txt, re.M)
        out["bytes_" + d], out["pkts_" + d] = sum(int(b) for b, _ in c), sum(int(k) for _, k in c)
    out["raw"] = "\n".join(l.rstrip() for l in txt.splitlines() if l.strip())[:1800]      # swanctl output: no secret in it
    return out


def parse_macsec(txt):
    if txt is None:
        return {"state": "unknown"}
    if not txt.strip():
        return {"state": "idle"}
    if txt.startswith("waiting"):
        return {"state": "waiting"}
    m = re.search(r"^macsec\d+@(\S+)\s+(\S+)\s+(\S+)", txt, re.M)
    out = {"state": "up" if m and m.group(2) == "UP" else "down", "nic": m.group(1) if m else None, "mac": m.group(3) if m else None}
    m = re.search(r"cipher suite: (\S+)", txt)
    out["cipher"] = m.group(1).rstrip(",") if m else None
    m = re.search(r"TXSC: (\w+) on SA (\d)", txt)
    out["sci"], out["tx_an"] = (m.group(1), int(m.group(2))) if m else (None, None)
    # per-direction SAs ("1: PN 10, state on, key <id>"); the stats lines before the first SA of a side are the channel totals
    sas, side, insa, stats = [], None, False, {"tx": {}, "rx": {}}
    lines = txt.splitlines()
    for i, ln in enumerate(lines):
        if "TXSC:" in ln or "RXSC:" in ln:
            side, insa = ("tx" if "TXSC:" in ln else "rx"), False
            continue
        m = re.match(r"\s+(\d): PN (\d+), state (\w+), key (\w+)", ln)
        if m and side:
            insa = True
            sas.append({"dir": side, "an": int(m.group(1)), "pn": int(m.group(2)), "on": m.group(3) == "on", "key_id": m.group(4)[:8]})
        elif ln.strip().startswith("stats:") and side and not insa and i + 1 < len(lines):
            names, vals = ln.split(":", 1)[1].split(), lines[i + 1].split()
            stats[side].update({n: int(v) for n, v in zip(names, vals) if v.isdigit()})
    out["sas"] = sas
    out["tx_pkts"] = stats["tx"].get("OutPktsEncrypted", 0) + stats["tx"].get("OutPktsProtected", 0)
    out["rx_pkts"] = stats["rx"].get("InPktsOK", 0)
    out["rx_bad"] = sum(stats["rx"].get(k, 0) for k in ("InPktsInvalid", "InPktsNotValid"))
    out["tx_bytes"] = stats["tx"].get("OutOctetsEncrypted", 0) + stats["tx"].get("OutOctetsProtected", 0)
    out["rx_bytes"] = stats["rx"].get("InOctetsDecrypted", 0) + stats["rx"].get("InOctetsValidated", 0)
    return out


def ssh_info(directory):
    """Public half of the rotated SSH key pair (never the private key): the key and its fingerprint."""
    try:
        pub = open(os.path.join(directory, "id_ed25519.pub")).read().strip()
        fp = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(pub.split()[1])).digest()).decode().rstrip("=")
    except (OSError, IndexError, ValueError):
        return None
    return {"pub": pub[:140], "fp": fp}


NIC_ROLES = (("ens4", "k3s"), ("ens5", "encryptor"), ("ens6", "KME"), ("ens7", "MACsec"))


def nic_info(nic):
    """What this node itself sees of a NIC: carrier and IPv4 address. It has no Fabric credentials and no ip tool."""
    base = "/sys/class/net/" + nic
    if not os.path.isdir(base):
        return {"nic": nic, "present": False, "up": False, "addr": None}
    try:
        up = open(base + "/carrier").read().strip() == "1"      # reading it fails while the NIC is down administratively
    except OSError:
        up = False
    addr = None
    try:
        import fcntl, struct
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            req = struct.pack("256s", nic[:15].encode())
            ip = socket.inet_ntoa(fcntl.ioctl(sk.fileno(), 0x8915, req)[20:24])        # SIOCGIFADDR
            mask = socket.inet_ntoa(fcntl.ioctl(sk.fileno(), 0x891b, req)[20:24])      # SIOCGIFNETMASK
        addr = "%s/%d" % (ip, bin(struct.unpack(">I", socket.inet_aton(mask))[0]).count("1"))
    except OSError:
        pass
    return {"nic": nic, "present": True, "up": up, "addr": addr}


def tcp_latency_ms(host, port, n=3):
    """Median TCP connect time to the peer API: a latency figure that needs no ping binary or root."""
    vals = []
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            with socket.create_connection((host, port), timeout=2):
                vals.append((time.perf_counter() - t0) * 1000)
        except OSError:
            pass
    return round(sorted(vals)[len(vals) // 2], 1) if vals else None


def probe(host, port, n=5):
    """Reachability of the slave side: TCP connects to the peer API port (loss and latency), then the API call itself."""
    ms = []
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            with socket.create_connection((host, port), timeout=2):
                ms.append((time.perf_counter() - t0) * 1000)
        except OSError:
            pass
        time.sleep(0.1)
    ms.sort()
    return {"sent": n, "ok": len(ms), "loss_pct": round(100 * (n - len(ms)) / n),
            "min": round(ms[0], 1) if ms else None, "median": round(ms[len(ms) // 2], 1) if ms else None, "max": round(ms[-1], 1) if ms else None}


def load_auth(path):
    """Console login: a file with one line  user:pbkdf2:<iterations>:<salt hex>:<hash hex>  (written by Day 0)."""
    try:
        user, kind, it, salt, h = open(path).read().strip().split(":")
        assert kind == "pbkdf2"
        return {"user": user, "iter": int(it), "salt": bytes.fromhex(salt), "hash": bytes.fromhex(h)}
    except (OSError, ValueError, AssertionError):
        return None


def check_login(header, creds):
    """Basic auth against the stored hash; constant-time comparisons; a failure costs one second."""
    ok = False
    try:
        scheme, _, b64 = (header or "").partition(" ")
        user, _, pw = base64.b64decode(b64).decode().partition(":")
        if scheme.lower() == "basic" and creds:
            h = hashlib.pbkdf2_hmac("sha256", pw.encode(), creds["salt"], creds["iter"])
            ok = hmac.compare_digest(h, creds["hash"]) & hmac.compare_digest(user.encode(), creds["user"].encode())
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        time.sleep(1)
    return ok


class Console:
    def __init__(self, ex):
        self.ex, self.cfg = ex, ex.cfg.get("console", {})
        self.persist = self.cfg.get("persist", "/persist/console.json")
        self.web = self.cfg.get("web", "/app/console")
        self.state = {"linked": False, "fabric": "", "labels": {}}
        self._kme_peer = None
        try:
            self.state.update(json.load(open(self.persist)))
        except (OSError, ValueError):
            pass
        self.hosts = {"localhost", "127.0.0.1", "::1"} | set(self.cfg.get("hosts", []))
        self.auth_file = self.cfg.get("auth_file")          # set: every request needs the login (fail closed if the file is missing)
        self.creds = load_auth(self.auth_file) if self.auth_file else None
        self._lat = (0, None)
        u = urllib.parse.urlparse(ex.cfg["peer"]["url"])
        self.peer_host, self.peer_port = u.hostname, u.port or 8444

    def save(self):
        atomic_write(self.persist, json.dumps(self.state), 0o600)

    def latency(self):
        return self._lat[1]

    def poll_latency(self):
        """Peer API latency, measured in the background: the status call returns at once even when the peer is down."""
        while True:
            self._lat = (time.time(), tcp_latency_ms(self.peer_host, self.peer_port))
            try:                                  # the other appliance's KME, over the KME channel
                u = urllib.parse.urlparse(self.ex.peer_get("/v1/status", timeout=3)["kme"])
                self._kme_peer = tcp_latency_ms(u.hostname, u.port or 80)
            except Exception:  # noqa: BLE001 - peer down
                self._kme_peer = None
            time.sleep(5)

    def nics(self):
        out = []
        for nic, role in NIC_ROLES:
            i = nic_info(nic); i["role"] = role
            i["ms"] = self.latency() if nic == "ens5" else self._kme_peer if nic == "ens6" else None
            out.append(i)
        return out

    def labels(self, body):
        """Names of the Fabric device link groups, typed by the user and only displayed."""
        keys = {n for n, _ in NIC_ROLES}
        self.state["labels"] = {k: str(v)[:80] for k, v in (body.get("labels") or {}).items() if k in keys and str(v).strip()}
        self.save()
        return 200, {"ok": True}

    def status(self):
        ex = self.ex
        mine = [dict(name=n, type=c["type"], interval=c.get("interval", 3600), **ex.state[n]) for n, c in ex.cons.items()]
        out = {"now": time.time(), "sae_id": ex.cfg["sae_id"], "kme": ex.cfg["kme"]["url"], "peer_addr": self.peer_host,
               "peer_sae": next(iter(ex.cons.values()))["peer_sae"], "consumers": mine,
               "ipsec": parse_ipsec(read_state(self.cfg.get("ipsec_file", "/state/ipsec.txt"))),
               "macsec": parse_macsec(read_state(self.cfg.get("macsec_file", "/state/macsec.txt"))),
               "latency_ms": self.latency(), "addr": ex.cfg["peer"].get("bind"), "kme_ms": ex.kme_ms, "kme_sim": bool(ex.cfg["kme"].get("sim")), "laptop": ex.laptop, "nics": self.nics(), "labels": dict(self.state.get("labels") or {}), "ssh": ssh_info(next((os.path.join(c.get("dir", "/ssh"), c["name"]) for c in ex.cons.values() if c["type"] == "ssh"), "/ssh/ssh")), "link": dict(self.state), "peer": None}
        if self.state["linked"]:
            try:
                out["peer"] = ex.peer_get("/v1/status")
            except Exception as e:  # noqa: BLE001
                out["peer"] = {"error": "%s: %s" % (type(e).__name__, e)}
        return out

    def link(self, body):
        """Link the slave: the peer must answer on its API. The Fabric connection is only a label (no Fabric credentials here)."""
        fabric = str(body.get("fabric", ""))[:120]
        try:
            peer = self.ex.peer_get("/v1/status")
        except Exception as e:  # noqa: BLE001
            return 502, {"error": "peer %s:%s does not answer (%s)" % (self.peer_host, self.peer_port, e)}
        self.state.update(linked=True, fabric=fabric); self.save()
        return 200, {"ok": True, "peer": peer}

    def test(self, body):
        """Test button: TCP reachability and latency to the slave, then its peer API (certificates included in ADVANCED)."""
        out = {"address": "%s:%s" % (self.peer_host, self.peer_port), "tcp": probe(self.peer_host, self.peer_port), "peer_api": None}
        if out["tcp"]["ok"]:
            t0 = time.perf_counter()
            try:
                p = self.ex.peer_get("/v1/status")
                out["peer_api"] = {"ok": True, "sae_id": p.get("sae_id"), "ms": round((time.perf_counter() - t0) * 1000)}
            except Exception as e:  # noqa: BLE001
                out["peer_api"] = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        out["ok"] = bool(out["tcp"]["ok"]) and bool(out["peer_api"] and out["peer_api"]["ok"])
        return 200, out

    def unlink(self):
        self.state.update(linked=False); self.save()
        return 200, {"ok": True}

    def rotate_now(self):
        for n, c in self.ex.cons.items():
            if c["role"] == "master":
                self.ex.wake[n].set()
        return 200, {"ok": True}


def serve_console(con):
    cfg = con.cfg

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            b = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b)

        def _guard(self):                     # Host guard (DNS rebinding), then the login when one is configured
            if urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname not in con.hosts:
                self._send(403, {"error": "bad host"}); return False
            if con.auth_file and not check_login(self.headers.get("Authorization"), con.creds):
                b = b'{"error": "login required"}'
                self.send_response(401); self.send_header("WWW-Authenticate", 'Basic realm="QKD Encryptor"')
                self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b)))
                self.end_headers(); self.wfile.write(b); return False
            return True

        def do_GET(self):
            if not self._guard():
                return
            if self.path == "/api/status":
                return self._send(200, con.status())
            files = {"/": ("index.html", "text/html"), "/index.html": ("index.html", "text/html"), "/equinix-logo.svg": ("equinix-logo.svg", "image/svg+xml")}
            if self.path in files:
                name, ctype = files[self.path]
                try:
                    return self._send(200, open(os.path.join(con.web, name), "rb").read(), ctype)
                except OSError:
                    pass
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._guard():
                return
            if self.headers.get("X-Console") != "1":
                return self._send(403, {"error": "missing X-Console header"})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                fn = {"/api/link": lambda: con.link(body), "/api/labels": lambda: con.labels(body), "/api/unlink": con.unlink, "/api/test": lambda: con.test(body), "/api/rotate": con.rotate_now}.get(self.path)
                if not fn:
                    return self._send(404, {"error": "not found"})
                code, out = fn()
                self._send(code, out)
            except Exception as e:  # noqa: BLE001
                self._send(400, {"error": str(e)})

    srv = make_server(cfg.get("bind", "127.0.0.1"), cfg.get("port", 8080), H, "console")
    log.info("console on http://%s:%s (master only)", cfg.get("bind", "127.0.0.1"), cfg.get("port", 8080))
    srv.serve_forever()


def wait_for_files(cfg):
    """With https the KME/peer certificates are loaded after boot (Secret kme-tls): wait until they exist."""
    paths = [v for sec in ("kme", "peer") for k, v in cfg[sec].items() if k in ("ca", "cert", "key") and v]
    while not all(os.path.exists(p) for p in paths):
        log.warning("waiting for KME certificates: %s (see README: load them after boot)",
                    ", ".join(p for p in paths if not os.path.exists(p)))
        time.sleep(10)


def serve_health(port=8445):
    """Liveness endpoint on the loopback only: 200 while the process runs. The peer API and the console listen on addresses
    that may not exist yet (LOCAL_ADDR), so the probe must not depend on them."""
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")
        def log_message(self, *a):
            pass
    make_server("127.0.0.1", port, H, "health").serve_forever()


def run(path):
    cfg = json.load(open(path))
    wait_for_files(cfg)
    ex = Exchange(cfg)
    ex.start_probes()
    threading.Thread(target=serve_health, daemon=True).start()
    threading.Thread(target=serve_peer, args=(ex,), daemon=True).start()
    for c in cfg["consumers"]:
        if c["role"] == "master":
            threading.Thread(target=ex.master_loop, args=(c,), daemon=True).start()
    if cfg.get("console") and any(c["role"] == "master" for c in cfg["consumers"]):
        con = Console(ex)
        threading.Thread(target=con.poll_latency, daemon=True).start()
        threading.Thread(target=serve_console, args=(con,), daemon=True).start()
    while True:
        time.sleep(3600)


# ---------------------------------------------------------------- KME simulator (tests only)
def sim(port, bind="0.0.0.0", peer=None):
    """Lab KME. With --peer it models the QKD link between two sites: a key that was generated here (enc_keys) is handed to the
    peer simulator when its application asks for that key_ID (dec_keys), exactly once, like keys shared through a quantum link."""
    store, lock = {}, threading.Lock()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query)
            parts = u.path.strip("/").split("/")          # api v1 keys <sae> <op>
            out, code = {}, 200
            if len(parts) == 3 and parts[:2] == ["sim", "key"]:   # the simulated QKD link: the peer simulator takes a key
                with lock:
                    k = store.pop(parts[2], None)
                if k is None:
                    code = 404
                else:
                    out = {"key": base64.b64encode(k).decode()}
            elif len(parts) == 5 and parts[:3] == ["api", "v1", "keys"]:
                op = parts[4]
                if op == "status":
                    out = {"source_KME_ID": "SIM", "target_KME_ID": "SIM", "master_SAE_ID": "sim",
                           "slave_SAE_ID": parts[3], "key_size": 256, "stored_key_count": 1000,
                           "max_key_count": 1000, "max_key_per_request": 128, "max_key_size": 1024,
                           "min_key_size": 64, "max_SAE_ID_count": 0}
                elif op == "enc_keys":
                    n, size = int(q.get("number", ["1"])[0]), int(q.get("size", ["256"])[0])
                    keys = []
                    for _ in range(n):
                        kid, k = str(uuid.uuid4()), os.urandom(size // 8)
                        with lock:
                            store[kid] = k
                        keys.append({"key_ID": kid, "key": base64.b64encode(k).decode()})
                    out = {"keys": keys}
                elif op == "dec_keys":
                    keys = []
                    for kid in q.get("key_ID", []):
                        with lock:
                            k = store.pop(kid, None)      # one-time delivery, like a real KME
                        if k is None and peer:
                            try:
                                with urllib.request.urlopen(peer.rstrip("/") + "/sim/key/" + urllib.parse.quote(kid), timeout=3) as r:
                                    k = base64.b64decode(json.load(r)["key"])
                            except Exception:  # noqa: BLE001 - unknown there too: reported below
                                k = None
                        if k is None:
                            code, out = 400, {"message": "unknown key_ID " + kid}; break
                        keys.append({"key_ID": kid, "key": base64.b64encode(k).decode()})
                    else:
                        out = {"keys": keys}
                else:
                    code = 404
            else:
                code = 404
            body = json.dumps(out).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    log.warning("KME simulator on %s:%d (peer %s) - keys are random and in memory, NOT QKD", bind, port, peer or "none")
    make_server(bind, port, H, "KME simulator").serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run"); r.add_argument("-c", "--config", default="/etc/qkd/config.json")
    s = sub.add_parser("sim"); s.add_argument("--port", type=int, default=8443); s.add_argument("--bind", default="0.0.0.0"); s.add_argument("--peer", default=None)
    a = ap.parse_args()
    run(a.config) if a.cmd == "run" else sim(a.port, a.bind, a.peer)
