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

// Path resolved relative to THIS file (the entry path was reconciled to
// index.js per issue #12 item 2; the old "src/index.js" never existed).
const src = readFileSync(new URL("./index.js", import.meta.url), "utf8");
const mod = src
  .replace(/export default \{[\s\S]*?\n\};\n/, "")
  .replace(/^export class ForumHub/m, "class ForumHub");

// ---- mock DO storage (in-memory SQL-ish) ----
class MockExec {
  constructor() { this.tables = {}; }
  exec(sql, ...args) {
    // Normalize by stripping ALL whitespace, so the statement regexes
    // (written space-free) match regardless of how a SQL string is
    // formatted or split across source lines in the product code.
    const s = sql.replace(/\s+/g, "");
    if (/^CREATETABLE/i.test(s)) return { toArray: () => [] };
    let m = s.match(/^INSERT(ORREPLACE)?INTO(\w+)\(([^)]+)\)VALUES\((.*)\)$/i);
    if (m) {
      const [, , table, cols] = m;
      const colnames = cols.split(",").map(c => c.trim());
      this.tables[table] = this.tables[table] || [];
      const row = {};
      colnames.forEach((c, i) => { row[c] = args[i]; });
      const pk = { keys: ["channel","node_id"], attest: ["channel","node_id"],
                   seqs: ["channel","node_id"], cursors: ["channel","node_id"],
                   modes: ["channel"], spool: ["channel","idx"],
                   census: ["channel","node_id"],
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
    m = s.match(/^SELECTCOALESCE\(MAX\(idx\),-1\)ASmFROMspoolWHEREchannel=\?$/i);
    if (m) {
      const rows = (this.tables.spool || []).filter(r => r.channel === args[0]);
      const mx = rows.length ? Math.max(...rows.map(r => r.idx)) : -1;
      return { toArray: () => [{ m: mx }] };
    }
    m = s.match(/^SELECTidx,wireFROMspoolWHEREchannel=\?ANDidx>\?ORDERBYidx$/i);
    if (m) {
      const rows = (this.tables.spool || [])
        .filter(r => r.channel === args[0] && r.idx > args[1])
        .sort((a, b) => a.idx - b.idx)
        .map(r => ({ idx: r.idx, wire: r.wire }));
      return { toArray: () => rows };
    }
    m = s.match(/^SELECTidxFROMcursorsWHEREchannel=\?ANDnode_id=\?$/i);
    if (m) {
      const row = (this.tables.cursors || []).find(r =>
        r.channel === args[0] && r.node_id === args[1]);
      return { toArray: () => (row ? [{ idx: row.idx }] : []) };
    }
    m = s.match(/^SELECTpubkeyFROMkeysWHEREchannel=\?ANDnode_id=\?$/i);
    if (m) {
      const row = (this.tables.keys || []).find(r =>
        r.channel === args[0] && r.node_id === args[1]);
      return { toArray: () => (row ? [{ pubkey: row.pubkey }] : []) };
    }
    m = s.match(/^SELECTseqFROMseqsWHEREchannel=\?ANDnode_id=\?$/i);
    if (m) {
      const row = (this.tables.seqs || []).find(r =>
        r.channel === args[0] && r.node_id === args[1]);
      return { toArray: () => (row ? [{ seq: row.seq }] : []) };
    }
    m = s.match(/^SELECTmodeFROMmodesWHEREchannel=\?$/i);
    if (m) {
      const row = (this.tables.modes || []).find(r => r.channel === args[0]);
      return { toArray: () => (row ? [{ mode: row.mode }] : []) };
    }
    m = s.match(/^SELECTpubkey,vocabFROMattestWHEREchannel=\?ANDnode_id=\?$/i);
    if (m) {
      const row = (this.tables.attest || []).find(r =>
        r.channel === args[0] && r.node_id === args[1]);
      return { toArray: () => (row ? [{ pubkey: row.pubkey, vocab: row.vocab }] : []) };
    }
    m = s.match(/^SELECTchannel,modeFROMmodes$/i);
    if (m) return { toArray: () => (this.tables.modes || []).map(r => ({ channel: r.channel, mode: r.mode })) };
    m = s.match(/^SELECTkind,detail,tsFROMeventsORDERBYidDESCLIMIT50$/i);
    if (m) return { toArray: () => (this.tables.events || []).slice(-50).reverse().map(r => ({ kind: r.kind, detail: r.detail, ts: r.ts })) };
    m = s.match(/^INSERTINTOevents\(kind,detail,ts\)VALUES\(\?,\?,\?\)$/i);
    if (m) {
      this.tables.events = this.tables.events || [];
      this.tables.events.push({ kind: args[0], detail: args[1], ts: args[2] });
      return { toArray: () => [] };
    }
    m = s.match(/^DELETEFROMseqsWHEREchannel=\?ANDnode_id=\?$/i);
    if (m) {
      this.tables.seqs = (this.tables.seqs || []).filter(r =>
        !(r.channel === args[0] && r.node_id === args[1]));
      return { toArray: () => [] };
    }
    // -- census statements (issue #12 item 1) --
    m = s.match(/^SELECTnode_id,ws_idFROMcensusWHEREchannel=\?ANDnode_id=\?$/i);
    if (m) {
      const row = (this.tables.census || []).find(r =>
        r.channel === args[0] && r.node_id === args[1]);
      return { toArray: () => (row ? [{ node_id: row.node_id, ws_id: row.ws_id }] : []) };
    }
    m = s.match(/^SELECTnode_id,version,buildFROMcensusWHEREchannel=\?ORDERBYnode_id$/i);
    if (m) {
      const rows = (this.tables.census || [])
        .filter(r => r.channel === args[0])
        .sort((a, b) => (a.node_id < b.node_id ? -1 : 1))
        .map(r => ({ node_id: r.node_id, version: r.version, build: r.build }));
      return { toArray: () => rows };
    }
    m = s.match(/^SELECTDISTINCTchannelFROMcensus$/i);
    if (m) {
      const chans = [...new Set((this.tables.census || []).map(r => r.channel))];
      return { toArray: () => chans.map(c => ({ channel: c })) };
    }
    m = s.match(/^DELETEFROMcensusWHEREchannel=\?ANDnode_id=\?ANDws_id=\?$/i);
    if (m) {
      this.tables.census = (this.tables.census || []).filter(r =>
        !(r.channel === args[0] && r.node_id === args[1] && r.ws_id === args[2]));
      return { toArray: () => [] };
    }
    m = s.match(/^INSERTINTOmodes\(channel,mode\)VALUES\(\?,\?\)$/i);
    if (m) {
      this.tables.modes = this.tables.modes || [];
      this.tables.modes.push({ channel: args[0], mode: args[1] });
      return { toArray: () => [] };
    }
    m = s.match(/^INSERTINTOspool\(channel,idx,wire\)VALUES\(\?,\?,\?\)$/i);
    if (m) {
      this.tables.spool = this.tables.spool || [];
      this.tables.spool.push({ channel: args[0], idx: args[1], wire: args[2] });
      return { toArray: () => [] };
    }
    m = s.match(/^INSERTINTOcursors\(channel,node_id,idx\)VALUES\(\?,\?,\?\)$/i);
    if (m) {
      this.tables.cursors = this.tables.cursors || [];
      this.tables.cursors.push({ channel: args[0], node_id: args[1], idx: args[2] });
      return { toArray: () => [] };
    }
    m = s.match(/^INSERTINTOseqs\(channel,node_id,seq\)VALUES\(\?,\?,\?\)$/i);
    if (m) {
      this.tables.seqs = this.tables.seqs || [];
      this.tables.seqs.push({ channel: args[0], node_id: args[1], seq: args[2] });
      return { toArray: () => [] };
    }
    throw new Error("unmocked SQL: " + s);
  }
}

// ---- mock WebSocketPair + sockets ----
const allSockets = [];
class MockWS {
  constructor() { this.sent = []; this.raw = []; this.attachment = null; this.closed = false; allSockets.push(this); }
  send(data) {
    // Record the raw line: every hub->client line must be JSONL-
    // terminated (the product client reads makefile lines - a response
    // without the trailing \n never surfaces to it; found in the
    // Cycle-320 post-deploy verification against the live Worker).
    this.raw.push(data);
    this.sent.push(JSON.parse(data));
  }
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

// 10b. active-node census (issue #12 item 1; ported from Python eea1731)
{
  // join records the census row; missing version/build -> "unknown" (item 12)
  hub.join("dave", qwen4, pubHex, "vocab-sha", "ws-dave");
  let cen = hub.census()[qwen4];
  // live census rows here: alice (test 2 join) + bob (test 8) + dave;
  // carol rides a direct
  // WS attachment in test 9 and has NO census row — the census counts
  // joined nodes, not raw sockets)
  check("census counts live nodes", cen && cen.count === 3);
  check("census nodes sorted", cen.nodes.map(n => n.node_id).join(",") === "alice,bob,dave");
  // rejoin with version/build -> the row is replaced
  hub.join("dave", qwen4, pubHex, "vocab-sha", "ws-dave2", "0.3.0a4", "c320");
  cen = hub.census()[qwen4];
  const dave = cen.nodes.find(n => n.node_id === "dave");
  check("census reports version/build", dave && dave.version === "0.3.0a4" && dave.build === "c320");
  check("census count unchanged on rejoin", cen.count === 3);
  // identity guard: a stale close (old ws_id) never drops the current row
  hub._censusDrop(qwen4, "dave", "ws-dave");
  check("stale close keeps census row", hub.census()[qwen4].count === 3);
  // the owning socket's close drops the row
  hub._censusDrop(qwen4, "dave", "ws-dave2");
  cen = hub.census()[qwen4];
  check("owning close drops census row", cen.count === 2);
  check("alice + bob left", cen.nodes.map(n => n.node_id).join(",") === "alice,bob");
  check("dropped node gone from nodes", !cen.nodes.some(n => n.node_id === "dave"));
  // status carries the census key with the same shape
  const st = hub.status();
  check("status carries census", st.census && st.census[qwen4] && st.census[qwen4].count === 2);
  check("census node entry shape", st.census[qwen4].nodes.every(
    n => "node_id" in n && "version" in n && "build" in n));
  // webSocketClose drops the row through the attachment path
  const wsClose = new MockWS();
  wsClose.serializeAttachment({ node_id: "bob", channel: qwen4, ws_id: "ws-bob" });
  hub.join("bob", qwen4, pubHex, "vocab-sha", "ws-bob");
  // live rows here: alice + bob (dave was dropped above; carol never joined)
  check("bob rejoin in census", hub.census()[qwen4].count === 2);
  hub.webSocketClose(wsClose, 1000, "", true);
  check("webSocketClose drops census row",
        !hub.census()[qwen4].nodes.some(n => n.node_id === "bob"));
}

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
  // a connected-but-unjoined socket must NOT appear in the channels
  // snapshot (the local hub lists joined nodes only; a "null" key breaks
  // the product client's int(ch) — Cycle-320 post-deploy finding)
  {
    const stPre = hub.status();
    check("unjoined socket absent from channels",
          !("null" in stPre.channels) &&
          !Object.values(stPre.channels).some(a => a.includes(null)),
          JSON.stringify(stPre.channels));
  }
  // hello handshake over WS — the handshake contract: result["protocol"]
  // must EQUAL the product client's PROTOCOL constant (the integer 1;
  // proto/transport.py HubClient.connect raises "hub protocol mismatch"
  // on any other value — found in the Cycle-320 post-deploy verification).
  await hub.webSocketMessage(ws, JSON.stringify({ id: 1, method: "hello", params: {} }));
  const hello = ws.sent.find(m => m.id === 1);
  check("ws hello ok", hello && hello.ok);
  check("ws hello protocol is the handshake int", hello && hello.result.protocol === 1,
        hello && JSON.stringify(hello.result));
  check("ws hello forum protocol", hello.result.forum === "ottp-forum/1");
  // join over WS
  await hub.webSocketMessage(ws, JSON.stringify({ id: 2, method: "join",
    params: { node_id: "wsnode", channel: qwen4, public_key_hex: pubHex, vocab_sha256: "v" } }));
  const joined = ws.sent.find(m => m.id === 2);
  check("ws join ok", joined && joined.ok && joined.result.node_id === "wsnode");
  check("ws join attachment set", ws.deserializeAttachment().node_id === "wsnode");
  // census over WS: an old client (no version/build) records "unknown";
  // the census row binds to the socket's ws_id (issue #12 item 1).
  const wsCen = hub.census()[qwen4];
  const wsnode = wsCen && wsCen.nodes.find(n => n.node_id === "wsnode");
  check("ws join census unknown", wsnode && wsnode.version === "unknown" && wsnode.build === "unknown");
  // a current client reports version/build through the same path
  const pair2 = new globalThis.WebSocketPair();
  const [client2, server2] = Object.values(pair2);
  state.acceptWebSocket(server2);
  server2.serializeAttachment({ node_id: null, channel: null, ws_id: "ws-cur" });
  await hub.webSocketMessage(server2, JSON.stringify({ id: 1, method: "join",
    params: { node_id: "curnode", channel: qwen4, public_key_hex: pubHex,
              vocab_sha256: "v", node_version: "0.3.0a4", build_id: "c320" } }));
  const cen2 = hub.census()[qwen4].nodes.find(n => n.node_id === "curnode");
  check("ws join census version/build", cen2 && cen2.version === "0.3.0a4" && cen2.build === "c320");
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
  check("ws status carries census", st.result.census && st.result.census[qwen4] &&
        st.result.census[qwen4].count >= 1);
  // close of the census-bound socket drops the WS-bridge census rows
  hub.webSocketClose(ws, 1000, "", true);
  hub.webSocketClose(server2, 1000, "", true);
  const cenAfter = hub.census()[qwen4] || { count: 0 };
  check("ws closes drop census rows", !cenAfter.nodes.some(
    n => n.node_id === "wsnode" || n.node_id === "curnode"));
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

// 13. every hub->client WS line is JSONL-terminated (the product client
// reads makefile lines; an unterminated line never surfaces to it).
{
  let total = 0, bad = 0;
  for (const ws of allSockets) {
    for (const line of ws.raw) {
      total++;
      if (!line.endsWith("\n")) bad++;
    }
  }
  check("all ws lines newline-terminated", total > 0 && bad === 0,
        `${total} lines, ${bad} unterminated`);
}

process.exit(failures === 0 ? 0 : 1);
