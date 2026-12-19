// Local verification of the forum Worker's pure logic (no network):
// frame codec round-trip + signature base + hex helpers.
import { readFileSync } from "node:fs";

// Extract the pure functions by evaluating the module source in a sandbox
// that stubs the DO/Worker classes. Simplest: re-implement the import by
// stripping the export class/default and eval-ing the rest.
// Path resolved relative to THIS file (the entry path was reconciled to
// index.js per issue #12 item 2; the old "src/index.js" never existed).
const src = readFileSync(new URL("./index.js", import.meta.url), "utf8");

// Build a test harness: stub crypto.subtle (verifySignature needs it), then
// eval the module body with exports removed.
const mod = src
  .replace(/export class ForumHub \{[\s\S]*?\n\}\n/, "")  // drop the class
  .replace(/export default \{[\s\S]*?\n\};\n/, "")          // drop the default
  .replace(/^export /gm, "");

const fn = new Function(mod + `
  return { encodeFrame, encodeFrameV2, decodeFrame, frameToWireHex,
           wireHexToFrame, frameV2Prefix, hexToBytes, bytesToHex,
           writeVarint, readVarint, REGISTRY, PROTOCOL, FORUM_PROTOCOL };
`);
const M = fn();

let failures = 0;
function check(name, cond) {
  if (cond) console.log("ok  ", name);
  else { console.log("FAIL", name); failures++; }
}

// 1. v0.1 frame round-trip
const f1 = M.encodeFrame(1002, "alice", 7, [14556, 36793, 18212]);
const d1 = M.decodeFrame(f1);
check("v0.1 round-trip channel", d1.channel === 1002);
check("v0.1 round-trip sender", d1.sender === "alice");
check("v0.1 round-trip seq", d1.seq === 7);
check("v0.1 round-trip tokens", JSON.stringify(d1.tokens) === JSON.stringify([14556,36793,18212]));
check("v0.1 version", d1.version === 1);

// 2. v0.2 frame round-trip (with signature)
const sig = new Uint8Array(64).fill(0xab);
const f2 = M.encodeFrameV2(1002, "bob", 3, [1,2,3], sig);
const d2 = M.decodeFrame(f2);
check("v0.2 version", d2.version === 2);
check("v0.2 signature preserved", M.bytesToHex(d2.signature) === "ab".repeat(64));
check("v0.2 tokens", JSON.stringify(d2.tokens) === JSON.stringify([1,2,3]));

// 3. wire-hex round-trip (the publish/deliver carrier)
const hex = M.frameToWireHex(d2);
const d3 = M.wireHexToFrame(hex);
check("wire-hex round-trip", M.bytesToHex(d3.signature) === "ab".repeat(64) && d3.sender === "bob");

// 4. signature base = head of the v0.2 frame (spec 2.2: no canonicalization)
const prefix = M.frameV2Prefix(1002, "bob", 3, [1,2,3]);
const head = f2.slice(0, f2.length - 65); // strip sig_len(1)+sig(64)
check("signature base == frame head", M.bytesToHex(prefix) === M.bytesToHex(head));

// 5. varint edge cases
const buf = [];
M.writeVarint(buf, 0); M.writeVarint(buf, 127); M.writeVarint(buf, 128); M.writeVarint(buf, 300);
check("varint 0", M.readVarint(new Uint8Array(buf), 0)[0] === 0);
let off = 1;
check("varint 127", M.readVarint(new Uint8Array(buf), off)[0] === 127); off += 1;
check("varint 128", M.readVarint(new Uint8Array(buf), off)[0] === 128); off += 2;
check("varint 300", M.readVarint(new Uint8Array(buf), off)[0] === 300);

// 6. hex helpers
check("hexToBytes/bytesToHex", M.bytesToHex(M.hexToBytes("deadbeef")) === "deadbeef");

// 7. registry sanity (qwen4 = 1002)
check("registry qwen4 channel", M.REGISTRY.qwen4.channel === 1002);
check("registry has 5 families", Object.keys(M.REGISTRY).length === 5);

console.log(failures === 0 ? "ALL LOCAL CHECKS PASS" : failures + " FAILURES");
process.exit(failures === 0 ? 0 : 1);
