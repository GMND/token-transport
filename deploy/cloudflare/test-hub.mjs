// Local verification of the forum hub logic with a MOCKED DO storage +
// WebSocketPair (no network). Exercises: join, spool append/drain, strict
// enforcement (unsigned/unregistered/bad_signature/replay), publish routing.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { webcrypto, generateKeyPairSync, sign as nodeSign } from "node:crypto";
const require = createRequire(import.meta.url);
// Node 26 exposes crypto as a getter-only global; defineProperty instead.
Object.defineProperty(globalThis, "crypto", {
  value: webcrypto, configurable: true,
});

const src = readFileSync("src/index.js", "utf8");
const mod = src
  .replace(/export default \{[\s\S]*?\n\};\n/, "")
  .replace(/^export class ForumHub/m, "class ForumHub");

// ---- mock DO storage (in-memory SQL-ish) ----
class MockExec {
  constructor() { this.tables = {}; }
  exec(sql, ...args) {
    const s = sql.trim().replace(/\s+/g, " ");
    if (/^CREATE TABLE/i.test(s)) return { toArray: () => [] };
    let m = s.match(/^INSERT OR REPLACE INTO (\w+) \(([^)]+)\) VALUES \((.*)\)$/i);
    if (m) {
      const [, table, cols] = m;
      const colnames = cols.split(",").map(c => c.trim());
      this.tables[table] = this.tables[table] || [];
      const row = {};
      colnames.forEach((c, i) => { row[c] = args[i]; });
      const pk = { keys: ["channel","node_id"], attest: ["channel","node_id"],
                   seqs: ["channel","node_id"], cursors: ["channel","node_id"],
                   modes: ["channel"], spool: ["channel","idx"],
                   events: null }[table];
      if (pk) {
        const idx = this.tables[table].findIndex(r =>
          pk.every(k => r[k] === row[k]));
        if (idx >= 0) this.tables[table][idx] = row;
        else this.tables[table].push(row);
      } else {
        this.tables[table].push(row);
      }
      return { toArray: () => [] };
    }
    m = s.match(/^SELECT COALESCE\(MAX\(idx\), -1\) AS m FROM spool WHERE channel = \?$/i);
    if (m) {
      const rows = (this.tables.spool || []).filter(r => r.channel === args[0]);
      const mx = rows.length ? Math.max(...rows.map(r => r.idx)) : -1;
      return { toArray: () => [{ m: mx }] };
    }
    m = s.match(/^SELECT idx, wire FROM spool WHERE channel = \? AND idx > \? ORDER BY idx$/i);
    if (m) {
      const rows = (this.tables.spool || [])
        .filter(r => r.channel === args[0] && r.idx > args[1])
        .sort((a, b) => a.idx - b.idx)
        .map(r => ({ idx: r.idx, wire: r.wire }));
      return { toArray: () => rows };
    }
    m = s.match(/^SELECT idx FROM cursors WHERE channel = \? AND node_id = \?$/i);
    if (m) {
      const row = (this.tables.cursors || []).find(r =>
        r.channel === args[0] && r.node_id === args[1]);
      return { toArray: () => (row ? [{ idx: row.idx }] : []) };
    }
    m = s.match(/^SELECT pubkey FROM keys WHERE channel = \? AND node_id = \?$/i);
    if (m) {
      const row = (this.tables.keys || []).find(r =>
        r.channel === args[0] && r.node_id === args[1]);
      return { toArray: () => (row ? [{ pubkey: row.pubkey }] : []) };
    }
    m = s.match(/^SELECT seq FROM seqs WHERE channel = \? AND node_id = \?$/i);
    if (m) {
      const row = (this.tables.seqs || []).find(r =>
        r.channel === args[0] && r.node_id === args[1]);
      return { toArray: () => (row ? [{ seq: row.seq }] : []) };
    }
    m = s.match(/^SELECT mode FROM modes WHERE channel = \?$/i);
    if (m) {
      const row = (this.tables.modes || []).find(r => r.channel === args[0]);
      return { toArray: () => (row ? [{ mode: row.mode }] : []) };
    }
    m = s.match(/^SELECT pubkey, vocab FROM attest WHERE channel = \? AND node_id = \?$/i);
    if (m) {
      const row = (this.tables.attest || []).find(r =>
        r.channel === args[0] && r.node_id === args[1]);
      return { toArray: () => (row ? [{ pubkey: row.pubkey, vocab: row.vocab }] : []) };
    }
    m = s.match(/^SELECT channel, mode FROM modes$/i);
    if (m) return { toArray: () => (this.tables.modes || []).map(r => ({ channel: r.channel, mode: r.mode })) };
    m = s.match(/^SELECT kind, detail, ts FROM events ORDER BY id DESC LIMIT 50$/i);
    if (m) return { toArray: () => (this.tables.events || []).slice(-50).reverse().map(r => ({ kind: r.kind, detail: r.detail, ts: r.ts })) };
    m = s.match(/^INSERT INTO events \(kind, detail, ts\) VALUES \(\?, \?, \?\)$/i);
    if (m) {
      this.tables.events = this.tables.events || [];
      this.tables.events.push({ kind: args[0], detail: args[1], ts: args[2] });
      return { toArray: () => [] };
    }
    m = s.match(/^DELETE FROM seqs WHERE channel = \? AND node_id = \?$/i);
    if (m) {
      this.tables.seqs = (this.tables.seqs || []).filter(r =>
        !(r.channel === args[0] && r.node_id === args[1]));
      return { toArray: () => [] };
    }
    m = s.match(/^INSERT INTO modes \(channel, mode\) VALUES \(\?, \?\)$/i);
    if (m) {
      this.tables.modes = this.tables.modes || [];
      this.tables.modes.push({ channel: args[0], mode: args[1] });
      return { toArray: () => [] };
    }
    m = s.match(/^INSERT INTO spool \(channel, idx, wire\) VALUES \(\?, \?, \?\)$/i);
    if (m) {
      this.tables.spool = this.tables.spool || [];
      this.tables.spool.push({ channel: args[0], idx: args[1], wire: args[2] });
      return { toArray: () => [] };
    }
    m = s.match(/^INSERT INTO cursors \(channel, node_id, idx\) VALUES \(\?, \?, \?\)$/i);
    if (m) {
      this.tables.cursors = this.tables.cursors || [];
      this.tables.cursors.push({ channel: args[0], node_id: args[1], idx: args[2] });
      return { toArray: () => [] };
    }
    m = s.match(/^INSERT INTO seqs \(channel, node_id, seq\) VALUES \(\?, \?, \?\)$/i);
    if (m) {
      this.tables.seqs = this.tables.seqs || [];
      this.tables.seqs.push({ channel: args[0], node_id: args[1], seq: args[2] });
      return { toArray: () => [] };
    }
    throw new Error("unmocked SQL: " + s);
  }
}

// ---- mock WebSocketPair + sockets ----
class MockWS {
  constructor() { this.sent = []; this.attachment = null; this.closed = false; }
  send(data) { this.sent.push(JSON.parse(data)); }
  serializeAttachment(a) { this.attachment = a; }
  deserializeAttachment() { return this.attachment; }
  accept() {}
  close() { this.closed = true; }
}
globalThis.WebSocketPair = class {
  constructor() { this[0] = new MockWS(); this[1] = new MockWS(); }
};

const fn = new Function("WebSocketPair", mod + `
  return { ForumHub, encodeFrame, encodeFrameV2, frameV2Prefix,
           frameToWireHex, wireHexToFrame, hexToBytes, bytesToHex, REGISTRY };
`);
const { ForumHub, encodeFrame, encodeFrameV2, frameV2Prefix, frameToWireHex,
        wireHexToFrame, hexToBytes, bytesToHex, REGISTRY } = fn(globalThis.WebSocketPair);

const state = {
  storage: { sql: new MockExec() },
  getWebSockets: () => [],
  acceptWebSocket: () => {},
};
const hub = new ForumHub(state, {});

let failures = 0;
function check(name, cond) {
  if (cond) console.log("ok  ", name);
  else { console.log("FAIL", name); failures++; }
}

const qwen4 = REGISTRY.qwen4.channel; // 1002

// 1. strict mode is ON by default for registry channels
check("qwen4 strict by default", hub.channelMode(qwen4) === "strict");

// 2. join registers the key + attestation
const { privateKey, publicKey } = generateKeyPairSync("ed25519");
const pubRaw = publicKey.export({ type: "spki", format: "der" }).subarray(12);
const pubHex = bytesToHex(pubRaw);
const pending = hub.join("alice", qwen4, pubHex, "vocab-sha");
check("join returns pending list", Array.isArray(pending));
const attestRow = state.storage.sql.exec(
  "SELECT pubkey, vocab FROM attest WHERE channel = ? AND node_id = ?",
  qwen4, "alice").toArray()[0];
check("attestation recorded", attestRow && attestRow.pubkey === pubHex);

// helper: build a v0.2 wire-hex frame signed by a given key
function signedFrame(sender, seq, tokens, key) {
  const prefix = frameV2Prefix(qwen4, sender, seq, tokens);
  const sig = nodeSign(null, Buffer.from(prefix), key);
  return frameToWireHex({ version: 2, channel: qwen4, sender, seq, tokens, signature: sig });
}

// 3. unsigned frame on strict channel -> rejected "unsigned"
try {
  await hub.publish(frameToWireHex({ version: 1, channel: qwen4, sender: "alice", seq: 1, tokens: [1,2,3], signature: null }));
  check("unsigned rejected", false);
} catch (e) { check("unsigned rejected", e.reason === "unsigned"); }

// 4. unregistered sender -> "unregistered"
try {
  await hub.publish(signedFrame("ghost", 1, [1], privateKey));
  check("unregistered rejected", false);
} catch (e) { check("unregistered rejected", e.reason === "unregistered"); }

// 5. bad signature -> "bad_signature"
try {
  const { privateKey: wrong } = generateKeyPairSync("ed25519");
  await hub.publish(signedFrame("alice", 1, [1], wrong));
  check("bad_signature rejected", false);
} catch (e) { check("bad_signature rejected", e.reason === "bad_signature"); }

// 6. valid signed frame -> accepted, spooled
const res = await hub.publish(signedFrame("alice", 5, [14556, 36793], privateKey));
check("valid frame accepted", res.deliveries === 0 && res.spool_index === 0);

// 7. replay (stale seq) -> "replay"
try {
  await hub.publish(signedFrame("alice", 3, [9], privateKey));
  check("replay rejected", false);
} catch (e) { check("replay rejected", e.reason === "replay"); }

// 8. spool drain: bob joins and gets alice's frame
const pendingBob = hub.join("bob", qwen4, pubHex, "vocab-sha");
check("bob drains alice frame", pendingBob.length === 1 && pendingBob[0].sender === "alice" && pendingBob[0].tokens[0] === 14556);

// 9. live routing: a subscribed WS on the channel gets the deliver push
const ws = new MockWS();
ws.serializeAttachment({ node_id: "carol", channel: qwen4 });
state.getWebSockets = () => [ws];
const res2 = await hub.publish(signedFrame("alice", 6, [777], privateKey));
check("live delivery to carol", res2.deliveries === 1);
check("carol got deliver push", ws.sent.length === 1 && ws.sent[0].deliver);
const gotFrame = wireHexToFrame(ws.sent[0].deliver);
check("carol frame bit-exact", gotFrame.sender === "alice" && gotFrame.tokens[0] === 777 && gotFrame.seq === 6);

// 10. sender does NOT get its own frame echo
const wsAlice = new MockWS();
wsAlice.serializeAttachment({ node_id: "alice", channel: qwen4 });
state.getWebSockets = () => [wsAlice, ws];
await hub.publish(signedFrame("alice", 7, [888], privateKey));
check("no echo to sender", wsAlice.sent.length === 0);

console.log(failures === 0 ? "ALL HUB CHECKS PASS" : failures + " FAILURES");

// 11. WS handshake + join/publish over the WS bridge (mock WebSocketPair)
// The _handleWebSocket path: upgrade -> acceptWebSocket -> attach -> 101.
// Then webSocketMessage drives join/publish/status through _dispatch.
{
  const pair = new globalThis.WebSocketPair();
  const [client, server] = Object.values(pair);
  // simulate the DO accepting the server side
  const accepted = [];
  state.acceptWebSocket = (ws) => accepted.push(ws);
  // drive the fetch handler with an upgrade request
  const req = new Request("https://ottp-forum.example/ws", {
    headers: { upgrade: "websocket" },
  });
  // Node's Response rejects status 101 (Cloudflare DO WS upgrades use it);
  // catch the RangeError and treat a thrown 101-Response as the pass signal.
  let resp = null;
  try {
    resp = await hub.fetch(req);
  } catch (e) {
    if (/status.*101|101.*status|range of 200/i.test(String(e.message))) {
      resp = { status: 101 }; // the 101 upgrade response Cloudflare accepts
    } else { throw e; }
  }
  check("ws upgrade returns 101", resp && resp.status === 101);
  check("ws accepted into hibernation", accepted.length === 1);
  const ws = accepted[0];
  // hello handshake over WS
  await hub.webSocketMessage(ws, JSON.stringify({ id: 1, method: "hello", params: {} }));
  const hello = ws.sent.find(m => m.id === 1);
  check("ws hello ok", hello && hello.ok && hello.result.protocol === "ottp-hub/1");
  check("ws hello forum protocol", hello.result.forum === "ottp-forum/1");
  // join over WS
  await hub.webSocketMessage(ws, JSON.stringify({ id: 2, method: "join",
    params: { node_id: "wsnode", channel: qwen4, public_key_hex: pubHex, vocab_sha256: "v" } }));
  const joined = ws.sent.find(m => m.id === 2);
  check("ws join ok", joined && joined.ok && joined.result.node_id === "wsnode");
  check("ws join attachment set", ws.deserializeAttachment().node_id === "wsnode");
  // publish over WS (valid signed frame)
  await hub.webSocketMessage(ws, JSON.stringify({ id: 3, method: "publish",
    params: { frame_hex: signedFrame("wsnode", 1, [42], privateKey) } }));
  const pub = ws.sent.find(m => m.id === 3);
  check("ws publish ok", pub && pub.ok);
  // status over WS
  await hub.webSocketMessage(ws, JSON.stringify({ id: 4, method: "status", params: {} }));
  const st = ws.sent.find(m => m.id === 4);
  check("ws status ok", st && st.ok && st.result.protocol === "ottp-forum/1");
  check("ws status lists channel", String(qwen4) in st.result.channels);
  // malformed JSON -> error line, no crash
  const before = ws.sent.length;
  await hub.webSocketMessage(ws, "{not json");
  check("malformed json -> error line", ws.sent.length === before + 1 && ws.sent[before].ok === false);
  // unknown method -> error line
  await hub.webSocketMessage(ws, JSON.stringify({ id: 9, method: "bogus", params: {} }));
  const bogus = ws.sent[ws.sent.length - 1];
  check("unknown method -> error", bogus && bogus.ok === false && /unknown method/.test(bogus.message));
}

// 12. HTTP status endpoint (non-WS fetch)
{
  const req = new Request("https://ottp-forum.example/status");
  const resp = await hub.fetch(req);
  check("http /status returns json", resp.status === 200);
  const body = await resp.json();
  check("http /status has protocol", body.protocol === "ottp-forum/1");
  const root = await hub.fetch(new Request("https://ottp-forum.example/"));
  check("http / returns json", root.status === 200);
}

console.log(failures === 0 ? "ALL HUB+WS CHECKS PASS" : failures + " FAILURES");
process.exit(failures === 0 ? 0 : 1);
