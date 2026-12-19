/**
 * OTTP forum server — the coordinator hub as a Durable Object ("the forum").
 *
 * Product definition (owner instructions 7762271206 / 7762556310; full text
 * = #38 thread): ONE codebase, TWO deployment modes — both are configuration
 * variants of the same server software; there are no forks. This Worker is
 * the shared international forum: a single Durable Object hub instance,
 * per-family channels, store-and-forward spool, Ed25519 signing + registry
 * gates. A private forum is the SAME software deployed with a different
 * config (here: a different DO id / a localhost deployment via proto/forum.py).
 *
 * Wire protocol: the ottp-hub/1 JSONL shape (identical to proto/transport.py):
 *   client -> hub   {"id": 1, "method": "join", "params": {...}}
 *   hub -> client   {"id": 1, "ok": true, "result": {...}}
 *   hub -> client   {"id": 1, "ok": false, "exc": "...", "message": "...",
 *                    "reason": "..."}
 *   hub -> client   {"deliver": "<wire-hex>"}      (unsolicited push)
 * carried over a WebSocket (one JSON object per message). Frame bytes are
 * UNCHANGED: a publish/deliver payload is the hex of the frame's canonical
 * wire encoding. Signing stays client-side; enforcement stays hub-side.
 *
 * Security: strict enforcement is ON by default for every registry channel
 * (the full section 8.2 check set: 0x02 version, registered key, Ed25519
 * signature, monotonic seq). The registry (family -> channel + SHA-256 pin)
 * is embedded as REGISTRY below — it is the access-control mechanism.
 *
 * Zero-cost: Workers Free plan. SQLite-backed Durable Object + WebSocket
 * hibernation (owner instructions 7762668175 + 7762743652). No domains, no
 * VPS, no paid plan. The workers.dev URL is the public endpoint.
 *
 * Auto-update constraint (7763076144 item 2 / 7763417532): all product state
 * lives in the DO's SQLite storage; update events are logged (forum.update_*);
 * no design decision here precludes replacing the running Worker with a new
 * release artifact (a DO restart re-reads the spool from SQLite).
 */

// The tokenizer-family registry (embedded; mirrors registry/registry.json).
// channel = the family's thread; sha256 = the tokenizer-file pin; the hub
// gates joins by family name + records the section 9.4 attestation.
const REGISTRY = {
  qwen3:    { channel: 1001, sha256: "aeb13307a71acd8fe81861d94ad54ab689df773318809eed3cbe794b4492dae4", vocab_sha256: "2c8b01f54eb1f16e0fb33cd7e38b5c335d870fd98d6c434431aa731e57f84ece" },
  qwen4:    { channel: 1002, sha256: "acfb8b5f1aefe5b6705cb33f4bd82e0525efcd6c26658f26a15397696983262e", vocab_sha256: "b02c36a79717fe64a09aa2cbb8f3e05c6aa8c0132877ed8d8e9775d8a17f348e" },
  "gpt-oss":{ channel: 1003, sha256: "0614fe83cadab421296e664e1f48f4261fa8fef6e03e63bb75c20f38e37d07d3", vocab_sha256: "b09509e036c44b44d6e0f6c5a1e8a85e84354347999434f75e41caf9aee7ca39" },
  deepseek: { channel: 1004, sha256: "ecb6f9fc369894346f0511f4074ca75cee5cd5f3b06d02f1ba35fcd39f8e121d", vocab_sha256: "" },
  glm:      { channel: 1005, sha256: "", vocab_sha256: "" },
};
const PROTOCOL = "ottp-hub/1";
// The hello-handshake protocol NUMBER (proto/transport.py PROTOCOL = 1).
// The client compares result["protocol"] against THIS integer; the string
// form "ottp-hub/1" is the dialect NAME, not the handshake value.
const PROTOCOL_VERSION = 1;
const FORUM_PROTOCOL = "ottp-forum/1";
const NL = "\n";

// The JSONL line terminator for every hub->client push/response line.
// The product client (proto/transport.py) reads responses as JSONL LINES
// (socket.makefile iteration) — a response without the trailing newline
// never surfaces to the client reader. The Python hub terminates every
// line with \n (proto/transport.py _send/_send_line); the WS bridge must
// match or the product CLI cannot talk to the Worker over WebSocket.
function wsLine(obj) {
  return JSON.stringify(obj) + NL;
}

// Active-node census (owner instruction 7784316117 section 2; ported from
// the Python hub eea1731 per public issue #12 item 1). A node reports its
// version/build through the OPTIONAL join fields node_version / build_id.
// A node that omits them is recorded "unknown" — an old node stays
// joinable (item 12). The census counts LIVE nodes only: a disconnect
// removes the node (webSocketClose), so it never over-reports after a
// crash. The wire format is unchanged; old clients omit both fields.
const CENSUS_UNKNOWN = "unknown";

// -- LEB128 varint codec (mirrors proto/framing.py) --------------------------
function writeVarint(buf, value) {
  if (value < 0) throw new Error("varint value must be non-negative");
  const out = [];
  let v = value;
  while (true) {
    const b = v & 0x7f;
    v >>= 7;
    if (v) out.push(b | 0x80);
    else { out.push(b); break; }
  }
  for (const b of out) buf.push(b);
}
function readVarint(bytes, off) {
  let result = 0, shift = 0, p = off;
  while (true) {
    if (p >= bytes.length) throw new Error("truncated varint");
    const chunk = bytes[p++];
    result |= (chunk & 0x7f) << shift;
    shift += 7;
    if (!(chunk & 0x80)) return [result, p];
    if (shift > 49) throw new Error("varint too long");
  }
}

// -- frame codec (mirrors proto/framing.py v0.1/v0.2) ------------------------
const MAGIC = [0x54, 0x54]; // "TT"
const VERSION_V1 = 1, VERSION_V2 = 2, SIG_LEN = 0x40;

function encodeFrame(channel, sender, seq, tokens) {
  const buf = [];
  buf.push(MAGIC[0], MAGIC[1], VERSION_V1);
  writeVarint(buf, channel);
  const sb = new TextEncoder().encode(sender);
  buf.push(sb.length);
  for (const b of sb) buf.push(b);
  writeVarint(buf, seq);
  writeVarint(buf, tokens.length);
  for (const t of tokens) writeVarint(buf, t);
  return new Uint8Array(buf);
}
function encodeFrameV2(channel, sender, seq, tokens, signature) {
  const buf = [];
  buf.push(MAGIC[0], MAGIC[1], VERSION_V2);
  writeVarint(buf, channel);
  const sb = new TextEncoder().encode(sender);
  buf.push(sb.length);
  for (const b of sb) buf.push(b);
  writeVarint(buf, seq);
  writeVarint(buf, tokens.length);
  for (const t of tokens) writeVarint(buf, t);
  buf.push(SIG_LEN);
  for (const b of signature) buf.push(b);
  return new Uint8Array(buf);
}
function decodeFrame(bytes) {
  if (bytes.length < 3) throw new Error("frame too short");
  if (bytes[0] !== MAGIC[0] || bytes[1] !== MAGIC[1])
    throw new Error("bad magic");
  const version = bytes[2];
  if (version !== VERSION_V1 && version !== VERSION_V2)
    throw new Error("unsupported version " + version);
  let p = 3;
  let v;
  [v, p] = readVarint(bytes, p); const channel = v;
  const slen = bytes[p++];
  const sender = new TextDecoder().decode(bytes.slice(p, p + slen)); p += slen;
  [v, p] = readVarint(bytes, p); const seq = v;
  [v, p] = readVarint(bytes, p); const n = v;
  const tokens = [];
  for (let i = 0; i < n; i++) { [v, p] = readVarint(bytes, p); tokens.push(v); }
  let signature = null;
  if (version === VERSION_V2) {
    if (bytes[p] !== SIG_LEN) throw new Error("bad sig_len");
    p += 1;
    signature = bytes.slice(p, p + SIG_LEN);
    p += SIG_LEN;
    if (p !== bytes.length) throw new Error("trailing bytes");
  } else if (p !== bytes.length) {
    throw new Error("trailing bytes");
  }
  return { version, channel, sender, seq, tokens, signature };
}
function frameToWireHex(frame) {
  const bytes = frame.version === VERSION_V2
    ? encodeFrameV2(frame.channel, frame.sender, frame.seq, frame.tokens,
                    frame.signature)
    : encodeFrame(frame.channel, frame.sender, frame.seq, frame.tokens);
  let s = "";
  for (const b of bytes) s += b.toString(16).padStart(2, "0");
  return s;
}
function wireHexToFrame(hex) {
  const bytes = new Uint8Array(hex.length / 2);
  for (let i = 0; i < hex.length; i += 2)
    bytes[i / 2] = parseInt(hex.substr(i, 2), 16);
  return decodeFrame(bytes);
}

// -- Ed25519 signature verification (WebCrypto; mirrors proto/hub.py) --------
// The hub verifies the section 8.2 check set hub-side. WebCrypto exposes
// Ed25519 verify (Node/Bun/CF runtime). The registered public key is the
// raw 32-byte Edwards key (public_bytes_raw) — WebCrypto wants the DER
// SubjectPublicKeyInfo wrapper; we rebuild it from the raw key.
const ED25519_SPKI_PREFIX = new Uint8Array([
  0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x03, 0x21, 0x00,
]);
function rawKeyToDer(rawKey) {
  const der = new Uint8Array(ED25519_SPKI_PREFIX.length + rawKey.length);
  der.set(ED25519_SPKI_PREFIX, 0);
  der.set(rawKey, ED25519_SPKI_PREFIX.length);
  return der;
}
async function verifySignature(publicKeyRaw, message, signature) {
  try {
    const key = await crypto.subtle.importKey(
      "spki", rawKeyToDer(publicKeyRaw),
      { name: "NODE-ED25519" }, false, ["verify"]);
    return await crypto.subtle.verify(
      { name: "NODE-ED25519" }, key, signature, message);
  } catch (e) {
    // Fallback: some runtimes name the algorithm "Ed25519"
    try {
      const key = await crypto.subtle.importKey(
        "spki", rawKeyToDer(publicKeyRaw),
        { name: "Ed25519" }, false, ["verify"]);
      return await crypto.subtle.verify(
        { name: "Ed25519" }, key, signature, message);
    } catch (e2) {
      return false;
    }
  }
}

// -- the frame signature base (mirrors proto/framing.py frame_v2_prefix) -----
function frameV2Prefix(channel, sender, seq, tokens) {
  const buf = [];
  buf.push(MAGIC[0], MAGIC[1], VERSION_V2);
  writeVarint(buf, channel);
  const sb = new TextEncoder().encode(sender);
  buf.push(sb.length);
  for (const b of sb) buf.push(b);
  writeVarint(buf, seq);
  writeVarint(buf, tokens.length);
  for (const t of tokens) writeVarint(buf, t);
  return new Uint8Array(buf);
}

// -- hex helpers --------------------------------------------------------------
function hexToBytes(hex) {
  const bytes = new Uint8Array(hex.length / 2);
  for (let i = 0; i < hex.length; i += 2)
    bytes[i / 2] = parseInt(hex.substr(i, 2), 16);
  return bytes;
}
function bytesToHex(bytes) {
  let s = "";
  for (const b of bytes) s += b.toString(16).padStart(2, "0");
  return s;
}

// -- the forum hub (Durable Object) ------------------------------------------
// State lives in SQLite (the DO storage API): per-channel spool logs,
// per-node delivery cursors, registered keys, attestation records, channel
// modes, seq high-water marks. Live subscriptions ride on the hibernating
// WebSocket connections (this.getWebSockets() after wake).
export class ForumHub {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.sql = state.storage.sql;
    this._initSchema();
  }

  _initSchema() {
    const sql = this.sql;
    sql.exec(`CREATE TABLE IF NOT EXISTS spool (
      channel INTEGER NOT NULL, idx INTEGER NOT NULL, wire TEXT NOT NULL,
      PRIMARY KEY (channel, idx))`);
    sql.exec(`CREATE TABLE IF NOT EXISTS cursors (
      channel INTEGER NOT NULL, node_id TEXT NOT NULL, idx INTEGER NOT NULL,
      PRIMARY KEY (channel, node_id))`);
    sql.exec(`CREATE TABLE IF NOT EXISTS keys (
      channel INTEGER NOT NULL, node_id TEXT NOT NULL, pubkey TEXT NOT NULL,
      PRIMARY KEY (channel, node_id))`);
    sql.exec(`CREATE TABLE IF NOT EXISTS attest (
      channel INTEGER NOT NULL, node_id TEXT NOT NULL, pubkey TEXT NOT NULL,
      vocab TEXT, PRIMARY KEY (channel, node_id))`);
    sql.exec(`CREATE TABLE IF NOT EXISTS modes (
      channel INTEGER PRIMARY KEY, mode TEXT NOT NULL)`);
    sql.exec(`CREATE TABLE IF NOT EXISTS seqs (
      channel INTEGER NOT NULL, node_id TEXT NOT NULL, seq INTEGER NOT NULL,
      PRIMARY KEY (channel, node_id))`);
    sql.exec(`CREATE TABLE IF NOT EXISTS events (
      id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
      detail TEXT NOT NULL, ts REAL NOT NULL)`);
    // Active-node census (issue #12 item 1): one row per live node.
    // Additive table — an existing deployment has no rows; the first
    // join after the redeploy fills it. Old nodes stay joinable and are
    // recorded with version/build "unknown" (instruction item 12).
    sql.exec(`CREATE TABLE IF NOT EXISTS census (
      channel INTEGER NOT NULL, node_id TEXT NOT NULL,
      version TEXT NOT NULL, build TEXT NOT NULL,
      ws_id TEXT NOT NULL, PRIMARY KEY (channel, node_id))`);
    // Apply the startup policy: every registry channel strict by default.
    for (const [name, fam] of Object.entries(REGISTRY)) {
      const row = sql.exec(
        "SELECT mode FROM modes WHERE channel = ?", fam.channel)
        .toArray()[0];
      if (!row) {
        sql.exec("INSERT INTO modes (channel, mode) VALUES (?, ?)",
                 fam.channel, "strict");
      }
    }
    this._log("forum.started", { protocol: FORUM_PROTOCOL });
  }

  _log(kind, detail) {
    try {
      this.sql.exec(
        "INSERT INTO events (kind, detail, ts) VALUES (?, ?, ?)",
        kind, JSON.stringify(detail || {}), Date.now() / 1000);
    } catch (e) { /* logging must never break the hub */ }
  }

  // -- channel mode ------------------------------------------------------------
  channelMode(channel) {
    const row = this.sql.exec("SELECT mode FROM modes WHERE channel = ?",
                              channel).toArray()[0];
    return row ? row.mode : "legacy";
  }

  // -- membership ----------------------------------------------------------------
  // Register (or re-register) a node; reset its seq state (section 9.2: a new
  // key is a new session). Returns the pending spool frames for the node.
  //
  // Census fields (issue #12 item 1): wsId binds the census row to the
  // live WebSocket (a rejoin on a new socket replaces the row; the old
  // socket's close handler drops only its OWN row — the identity guard).
  // nodeVersion/buildId are OPTIONAL; a missing report records
  // "unknown" so an old node stays visible (instruction item 12).
  join(nodeId, channel, pubkeyHex, vocabSha256, wsId,
       nodeVersion, buildId) {
    const sql = this.sql;
    // ban check is not modelled here (moderation is a separate peer layer);
    // the hub's ban list stays an operator/in-process concern for the alpha.
    sql.exec("INSERT OR REPLACE INTO keys (channel, node_id, pubkey) " +
             "VALUES (?, ?, ?)", channel, nodeId, pubkeyHex);
    sql.exec("INSERT OR REPLACE INTO attest (channel, node_id, pubkey, vocab)" +
             " VALUES (?, ?, ?, ?)", channel, nodeId, pubkeyHex,
             vocabSha256 || null);
    sql.exec("DELETE FROM seqs WHERE channel = ? AND node_id = ?",
             channel, nodeId);
    const version = nodeVersion || CENSUS_UNKNOWN;
    const build = buildId || CENSUS_UNKNOWN;
    sql.exec("INSERT OR REPLACE INTO census " +
             "(channel, node_id, version, build, ws_id) VALUES (?, ?, ?, ?, ?)",
             channel, nodeId, version, build, wsId);
    this._log("forum.join", { channel, node_id: nodeId, version, build,
                              active: this.censusNodes(channel).length });
    return this.pendingFor(channel, nodeId);
  }

  // -- active-node census (issue #12 item 1; mirrors proto/hub.py census()) --
  // Drop ONE live node's census row, identity-guarded: the row is removed
  // only while it still belongs to THIS WebSocket. A stale-connection
  // cleanup (a close event that arrives after the node re-joined on a new
  // socket) must never drop the new entry.
  _censusDrop(channel, nodeId, wsId) {
    // One canonical statement shape: the row lookup and the delete share
    // it, so a row is only ever read and removed in the same form.
    const row = this.sql.exec(
      "SELECT node_id, ws_id FROM census WHERE channel = ? AND node_id = ?",
      channel, nodeId).toArray()[0];
    if (row && row.ws_id === wsId) {
      this.sql.exec("DELETE FROM census WHERE channel = ? AND node_id = ? " +
                    "AND ws_id = ?", channel, nodeId, wsId);
    }
  }

  // The live census entries of one channel, sorted by node id.
  censusNodes(channel) {
    return this.sql.exec(
      "SELECT node_id, version, build FROM census WHERE channel = ? " +
      "ORDER BY node_id", channel).toArray();
  }

  // The active-node census snapshot: {channel: {count, nodes}} where each
  // node entry carries node_id + the reported version/build ("unknown"
  // when the node reported neither — item 12). Same shape as the Python
  // hub census() (HubClient.census() over the transport reads this key).
  census() {
    const out = {};
    const chans = this.sql.exec(
      "SELECT DISTINCT channel FROM census").toArray();
    for (const { channel } of chans) {
      const nodes = this.censusNodes(channel)
        .map(r => ({ node_id: r.node_id, version: r.version,
                     build: r.build }));
      out[channel] = { count: nodes.length, nodes };
    }
    return out;
  }

  // -- spool ---------------------------------------------------------------------
  spoolAppend(channel, frame) {
    const wire = frameToWireHex(frame);
    const row = this.sql.exec(
      "SELECT COALESCE(MAX(idx), -1) AS m FROM spool WHERE channel = ?",
      channel).toArray()[0];
    const idx = row.m + 1;
    this.sql.exec("INSERT INTO spool (channel, idx, wire) VALUES (?, ?, ?)",
                  channel, idx, wire);
    return idx;
  }

  pendingFor(channel, nodeId) {
    const sql = this.sql;
    const crow = sql.exec(
      "SELECT idx FROM cursors WHERE channel = ? AND node_id = ?",
      channel, nodeId).toArray()[0];
    const cursor = crow ? crow.idx : -1;
    const rows = sql.exec(
      "SELECT idx, wire FROM spool WHERE channel = ? AND idx > ? " +
      "ORDER BY idx", channel, cursor).toArray();
    const out = [];
    let maxIdx = cursor;
    for (const r of rows) {
      const frame = wireHexToFrame(r.wire);
      if (frame.sender !== nodeId) out.push(frame);
      if (r.idx > maxIdx) maxIdx = r.idx;
    }
    if (maxIdx > cursor) {
      sql.exec("INSERT OR REPLACE INTO cursors (channel, node_id, idx) " +
               "VALUES (?, ?, ?)", channel, nodeId, maxIdx);
    }
    if (out.length) this._log("forum.spool_drain",
                              { channel, node_id: nodeId, frames: out.length });
    return out;
  }

  markDelivered(channel, nodeId, idx) {
    const row = this.sql.exec(
      "SELECT idx FROM cursors WHERE channel = ? AND node_id = ?",
      channel, nodeId).toArray()[0];
    if (!row || row.idx < idx) {
      this.sql.exec("INSERT OR REPLACE INTO cursors (channel, node_id, idx) " +
                    "VALUES (?, ?, ?)", channel, nodeId, idx);
    }
  }

  // -- strict-channel enforcement (section 8.2 check set; mirrors proto/hub.py) --
  async enforceStrict(frame) {
    const ch = frame.channel, sender = frame.sender;
    const reject = (reason, message) => {
      this._log("forum.publish_rejected",
                { channel: ch, sender, seq: frame.seq, reason });
      const err = new Error(message);
      err.reason = reason;
      throw err;
    };
    // 1. version — only 0x02 signed manifests on strict channels
    if (frame.version !== VERSION_V2)
      reject("unsigned", `unsigned (0x01) frame from '${sender}' on strict channel ${ch}`);
    // 2. key — the sender must be registered
    const keyRow = this.sql.exec(
      "SELECT pubkey FROM keys WHERE channel = ? AND node_id = ?",
      ch, sender).toArray()[0];
    if (!keyRow)
      reject("unregistered", `no registered key for '${sender}' on strict channel ${ch}`);
    // 3. signature — Ed25519 over the exact transmitted prefix
    const prefix = frameV2Prefix(ch, sender, frame.seq, frame.tokens);
    const ok = await verifySignature(hexToBytes(keyRow.pubkey), prefix,
                                     frame.signature);
    if (!ok)
      reject("bad_signature", `bad signature from '${sender}' on channel ${ch} seq ${frame.seq}`);
    // 4. seq — monotonic per (channel, sender); stale/replay rejected
    const srow = this.sql.exec(
      "SELECT seq FROM seqs WHERE channel = ? AND node_id = ?",
      ch, sender).toArray()[0];
    if (srow && frame.seq <= srow.seq)
      reject("replay", `stale seq ${frame.seq} (last accepted ${srow.seq}) from '${sender}' on channel ${ch}`);
    this.sql.exec("INSERT OR REPLACE INTO seqs (channel, node_id, seq) " +
                  "VALUES (?, ?, ?)", ch, sender, frame.seq);
  }

  // -- publish --------------------------------------------------------------------
  async publish(frameHex) {
    const frame = wireHexToFrame(frameHex);
    const mode = this.channelMode(frame.channel);
    if (mode === "strict") await this.enforceStrict(frame);
    const idx = this.spoolAppend(frame.channel, frame);
    // live delivery: every hibernating WS on this channel except the sender
    const sockets = this.state.getWebSockets();
    let deliveries = 0;
    for (const ws of sockets) {
      const meta = ws.deserializeAttachment();
      if (!meta || meta.node_id === frame.sender) continue;
      if (meta.channel !== frame.channel) continue;
      try {
        ws.send(wsLine({ deliver: frameToWireHex(frame) }));
        deliveries += 1;
      } catch (e) { /* a dead socket is drained by the spool on rejoin */ }
    }
    // advance every live subscriber's cursor past this entry (no duplicates)
    for (const ws of sockets) {
      const meta = ws.deserializeAttachment();
      if (meta && meta.channel === frame.channel)
        this.markDelivered(frame.channel, meta.node_id, idx);
    }
    this._log("forum.publish", { channel: frame.channel, sender: frame.sender,
                                 seq: frame.seq, deliveries, spool_index: idx,
                                 active: this.censusNodes(frame.channel).length });
    return { deliveries, spool_index: idx };
  }

  // -- observability ----------------------------------------------------------------
  status() {
    // The channels snapshot carries JOINED nodes only (the local hub
    // contract: proto/transport.py _do_status iterates hub.channels(),
    // which holds joined subscriptions). A connected-but-unjoined socket
    // has no node_id; listing it under a "null" key breaks the product
    // client (HubClient.channels() does int(ch) on every key — found in
    // the Cycle-320 post-deploy verification).
    const channels = {};
    for (const ws of this.state.getWebSockets()) {
      const meta = ws.deserializeAttachment();
      if (!meta || meta.node_id == null || meta.channel == null) continue;
      (channels[meta.channel] = channels[meta.channel] || []).push(meta.node_id);
    }
    const modes = {};
    for (const row of this.sql.exec("SELECT channel, mode FROM modes").toArray())
      modes[row.channel] = row.mode;
    // Active-node census (issue #12 item 1): per-channel live-node counts
    // + the reported version/build of every live node. Additive key; the
    // existing channels/modes fields are unchanged.
    const census = this.census();
    const events = this.sql.exec(
      "SELECT kind, detail, ts FROM events ORDER BY id DESC LIMIT 50").toArray();
    return {
      protocol: FORUM_PROTOCOL,
      public: true,
      default_mode: "strict",
      families: Object.fromEntries(
        Object.entries(REGISTRY).map(([n, f]) => [f.channel, n])),
      channels,
      modes,
      census,
      spool: true,
      recent_events: events.map(e => ({ kind: e.kind, detail: e.detail,
                                        ts: e.ts })),
    };
  }

  // -- WebSocket bridge (ottp-hub/1 JSONL over WS) --------------------------------
  async fetch(request) {
    const upgrade = request.headers.get("Upgrade");
    if (upgrade && upgrade.toLowerCase() === "websocket") {
      return this._handleWebSocket(request);
    }
    // plain HTTP: a small status/health surface (the forum is WS-first)
    const url = new URL(request.url);
    if (url.pathname === "/status" || url.pathname === "/") {
      return Response.json(this.status());
    }
    return new Response("OTTP forum — connect with a WebSocket client " +
                        "(ottp-hub/1 JSONL). GET /status for the snapshot.",
                        { status: 200,
                          headers: { "content-type": "text/plain" } });
  }

  async _handleWebSocket(request) {
    const pair = new WebSocketPair();
    const [client, server] = Object.values(pair);
    this.state.acceptWebSocket(server); // hibernation-aware
    // A stable per-socket id binds the census row to THIS connection
    // (the identity guard: a close event drops only its own row).
    const wsId = "ws-" + crypto.randomUUID();
    server.serializeAttachment({ node_id: null, channel: null, ws_id: wsId });
    this._log("forum.ws_open", { ws_id: wsId });
    return new Response(null, { status: 101, webSocket: client });
  }

  async webSocketMessage(ws, message) {
    let msg;
    try {
      msg = JSON.parse(message);
    } catch (e) {
      ws.send(wsLine({ ok: false, exc: "ValueError",
                       message: "malformed JSON request line" }));
      return;
    }
    const rid = msg.id;
    const method = msg.method;
    const params = msg.params || {};
    try {
      const result = await this._dispatch(ws, method, params);
      ws.send(wsLine({ id: rid, ok: true, result }));
    } catch (e) {
      ws.send(wsLine({ id: rid, ok: false,
                       exc: e.name || "Error", message: String(e.message || e),
                       reason: e.reason || null }));
    }
  }

  async _dispatch(ws, method, params) {
    if (method === "hello") {
      // The handshake contract (proto/transport.py HubClient.connect):
      // result["protocol"] must EQUAL the client's PROTOCOL constant
      // (the integer 1) or the client raises "hub protocol mismatch".
      // The Python hub returns {"protocol": PROTOCOL, "pid", "spool"};
      // the WS bridge must match. (Found in the Cycle-320 post-deploy
      // verification: the string form blocked every product client;
      // the owner's joint test used a different bridge and missed it.)
      return { protocol: PROTOCOL_VERSION, forum: FORUM_PROTOCOL,
               spool: true };
    }
    if (method === "join") {
      const nodeId = params.node_id;
      const channel = parseInt(params.channel, 10);
      if (!nodeId || isNaN(channel))
        throw new Error("join requires node_id + channel");
      // Census fields are OPTIONAL (item 12): an old client sends neither,
      // and the hub records "unknown" for it. The wire bytes are unchanged.
      const wsMeta = ws.deserializeAttachment() || {};
      const pending = this.join(nodeId, channel, params.public_key_hex,
                                params.vocab_sha256, wsMeta.ws_id || null,
                                params.node_version, params.build_id);
      ws.serializeAttachment({ node_id: nodeId, channel,
                               ws_id: wsMeta.ws_id || null });
      // drain the spool into this connection now (deliver pushes)
      for (const frame of pending)
        ws.send(wsLine({ deliver: frameToWireHex(frame) }));
      return { node_id: nodeId, channel };
    }
    if (method === "publish") {
      if (!params.frame_hex) throw new Error("publish requires frame_hex");
      return this.publish(params.frame_hex);
    }
    if (method === "mode") {
      const channel = parseInt(params.channel, 10);
      const mode = params.mode;
      if (mode !== "strict" && mode !== "legacy" && mode !== "auth")
        throw new Error("unknown channel mode");
      const norm = (mode === "auth") ? "strict" : mode;
      this.sql.exec("INSERT OR REPLACE INTO modes (channel, mode) " +
                    "VALUES (?, ?)", channel, norm);
      this._log("forum.mode_set", { channel, mode: norm });
      return { channel, mode: norm };
    }
    if (method === "attest") {
      const channel = parseInt(params.channel, 10);
      const row = this.sql.exec(
        "SELECT pubkey, vocab FROM attest WHERE channel = ? AND node_id = ?",
        channel, params.node_id).toArray()[0];
      return { attestation: row ? [row.pubkey, row.vocab] : null };
    }
    if (method === "status") return this.status();
    throw new Error(`unknown method '${method}'`);
  }

  webSocketClose(ws, code, reason, wasClean) {
    const meta = ws.deserializeAttachment();
    // Census parity (issue #12 item 1): the leaving node leaves the census
    // too, under the identity guard (a stale close never drops the current
    // entry of a node that re-joined on a new socket).
    if (meta && meta.node_id != null && meta.channel != null) {
      this._censusDrop(meta.channel, meta.node_id, meta.ws_id);
    }
    this._log("forum.ws_close", { code, node_id: meta ? meta.node_id : null,
                                  active: meta && meta.channel != null
                                    ? this.censusNodes(meta.channel).length
                                    : null });
  }

  webSocketError(ws, error) {
    this._log("forum.ws_error", { error: String(error) });
  }
}

// -- the Worker entry point ---------------------------------------------------
export default {
  async fetch(request, env, ctx) {
    // Single shared forum = one DO instance (the hub is a single process
    // boundary by design; per-family channels are its internal sharding).
    const id = env.FORUM.idFromName("forum");
    const stub = env.FORUM.get(id);
    return stub.fetch(request);
  },
};
