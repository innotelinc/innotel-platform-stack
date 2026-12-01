#!/usr/bin/env node
/**
 * Does a browser softphone's path actually work, or only look open?
 *
 * `webrtc-*` endpoints sat Unavailable for days while the only WSS listener
 * presented a self-signed `CN=telno` certificate, and the two names a browser
 * would dial either 404'd (a catch-all host) or pointed at the stopped FreePBX.
 * Checking TLS and a handshake proves neither of those things registers a
 * contact, so this does what the browser does: opens the socket a softphone
 * opens and sends a real SIP REGISTER, answering the 401 challenge.
 *
 * Usage:
 *   node webrtc-register-test.mjs wss://ws.zeus.innotel.us/ws webrtc-101 <password> [domain]
 *
 * Node 22+ has a global WebSocket, so there is no dependency to install.
 */

const [url, user, password, domain = "telno.innotel.site"] = process.argv.slice(2);
if (!url || !user || !password) {
  console.error("usage: node webrtc-register-test.mjs <wss-url> <user> <password> [domain]");
  process.exit(2);
}

const crypto = await import("node:crypto");
const md5 = (s) => crypto.createHash("md5").update(s).digest("hex");
const rnd = () => crypto.randomBytes(8).toString("hex");

const callId = rnd() + "@" + domain;
const fromTag = rnd();
const branch = "z9hG4bK" + rnd();
const cseq = 1;

function register(auth) {
  const lines = [
    `REGISTER sip:${domain} SIP/2.0`,
    `Via: SIP/2.0/WSS ${domain};branch=${branch};rport`,
    `Max-Forwards: 70`,
    `From: <sip:${user}@${domain}>;tag=${fromTag}`,
    `To: <sip:${user}@${domain}>`,
    `Call-ID: ${callId}`,
    `CSeq: ${cseq} REGISTER`,
    `Contact: <sip:${user}@${domain};transport=ws>;expires=300`,
    `Expires: 300`,
    `User-Agent: webrtc-register-test`,
    `Allow: INVITE, ACK, CANCEL, BYE, OPTIONS, REGISTER`,
  ];
  if (auth) lines.push(auth);
  lines.push("Content-Length: 0");
  return lines.join("\r\n") + "\r\n\r\n";
}

function challenge(header) {
  // WWW-Authenticate: Digest realm="x", nonce="y", qop="auth", algorithm=MD5
  const get = (k) => (header.match(new RegExp(k + '="?([^",]+)"?')) || [])[1];
  return { realm: get("realm"), nonce: get("nonce"), qop: get("qop") };
}

function authorization({ realm, nonce, qop }) {
  const nc = "00000001";
  const cnonce = rnd();
  const uri = `sip:${domain}`;
  const ha1 = md5(`${user}:${realm}:${password}`);
  const ha2 = md5(`REGISTER:${uri}`);
  const response = qop ? md5(`${ha1}:${nonce}:${nc}:${cnonce}:${qop}:${ha2}`) : md5(`${ha1}:${nonce}:${ha2}`);
  const parts = [
    `Digest username="${user}"`,
    `realm="${realm}"`,
    `nonce="${nonce}"`,
    `uri="${uri}"`,
    `response="${response}"`,
    `algorithm=MD5`,
  ];
  if (qop) parts.push(`qop=${qop}`, `nc=${nc}`, `cnonce="${cnonce}"`);
  return "Authorization: " + parts.join(", ");
}

const ws = new WebSocket(url, "sip");
let solved = false;

const timer = setTimeout(() => {
  console.error("FAIL  no final answer within 15 s");
  ws.close();
  process.exit(1);
}, 15000);

ws.addEventListener("open", () => {
  console.log(`open  ${url} (protocol=${ws.protocol || "none"})`);
  ws.send(register());
});

ws.addEventListener("message", (ev) => {
  const text = typeof ev.data === "string" ? ev.data : Buffer.from(ev.data).toString();
  const status = (text.match(/^SIP\/2\.0 (\d{3}) (.*)$/m) || []);
  if (!status[1]) return;
  console.log(`recv  ${status[1]} ${status[2]}`);
  if (status[1] === "401" && !solved) {
    const header = (text.match(/^WWW-Authenticate: (.*)$/mi) || [])[1] || "";
    const c = challenge(header);
    if (!c.realm || !c.nonce) {
      console.error("FAIL  challenge without realm/nonce");
      process.exit(1);
    }
    solved = true;
    ws.send(register(authorization(c)));
    return;
  }
  if (status[1] === "200" && solved) {
    const contact = (text.match(/^Contact: (.*)$/mi) || [])[1] || "";
    console.log(`PASS  registered (${contact.trim()})`);
    clearTimeout(timer);
    ws.close();
    process.exit(0);
  }
  if (Number(status[1]) >= 400) {
    console.error(`FAIL  ${status[1]} ${status[2]}`);
    clearTimeout(timer);
    ws.close();
    process.exit(1);
  }
});

ws.addEventListener("close", (ev) => {
  console.error(`close ${ev.code} ${ev.reason} (after ${solved ? "challenge" : "no answer"})`);
});

ws.addEventListener("error", (ev) => {
  console.error("FAIL  socket error:", (ev && ev.message) || ev);
  clearTimeout(timer);
  process.exit(1);
});
