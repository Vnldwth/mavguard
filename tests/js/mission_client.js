// Drive a mission upload/download against the simulator using the *real*
// frame-building code from the web UI, over a real socket.
//
// Unit tests on either side can agree with each other and both be wrong: the
// browser and the flight controller only have to agree on bytes. This is the
// only test that checks the two implementations actually interoperate.
//
// Usage: node mission_client.js <port>
// Prints JSON to stdout: {uploaded, downloaded, match}

const fs = require('fs');
const net = require('net');
const path = require('path');

// ── Load the builders straight out of index.html ─────────────────────
const html = fs.readFileSync(
  path.join(__dirname, '..', '..', 'mavguard', 'ui', 'index.html'), 'utf8');
const script = html.split('<script>')[1].split('</script>')[0];

// Evaluate the builder block as a unit and hand back what we need, rather
// than re-declaring its consts in this module's scope.
const block = script.slice(script.indexOf('const CRC_EXTRA'),
                           script.indexOf('function sendFrame'));
const {CRC_EXTRA, crc16mcrf4xx, buildFrame} = new Function(
  block + '\nreturn {CRC_EXTRA, crc16mcrf4xx, buildFrame};')();

const MISSION_COUNT = 44, MISSION_REQUEST_INT = 51, MISSION_ITEM_INT = 73,
      MISSION_ACK = 47, MISSION_REQUEST_LIST = 43;
const TARGET_SYSTEM = 1, TARGET_COMPONENT = 1;

const PLAN = [
  {lat: 33.9425,  lon: -118.4081, alt: 30, command: 22},   // TAKEOFF
  {lat: 33.9435,  lon: -118.4071, alt: 50, command: 16},   // WAYPOINT
  {lat: 33.9445,  lon: -118.4091, alt: 45, command: 16},   // WAYPOINT
  {lat: 33.9425,  lon: -118.4081, alt: 0,  command: 21},   // LAND
];

function missionCount(n) {
  const b = Buffer.alloc(5);
  b.writeUInt16LE(n, 0); b[2] = TARGET_SYSTEM; b[3] = TARGET_COMPONENT; b[4] = 0;
  return buildFrame(MISSION_COUNT, new Uint8Array(b));
}

function missionRequestInt(seq) {
  const b = Buffer.alloc(5);
  b.writeUInt16LE(seq, 0); b[2] = TARGET_SYSTEM; b[3] = TARGET_COMPONENT; b[4] = 0;
  return buildFrame(MISSION_REQUEST_INT, new Uint8Array(b));
}

function missionItemInt(seq, it) {
  const b = Buffer.alloc(37);
  b.writeFloatLE(0, 0); b.writeFloatLE(0, 4); b.writeFloatLE(0, 8); b.writeFloatLE(0, 12);
  b.writeInt32LE(Math.round(it.lat * 1e7), 16);
  b.writeInt32LE(Math.round(it.lon * 1e7), 20);
  b.writeFloatLE(it.alt, 24);
  b.writeUInt16LE(seq, 28);
  b.writeUInt16LE(it.command, 30);
  b[32] = TARGET_SYSTEM; b[33] = TARGET_COMPONENT;
  b[34] = 3; b[35] = seq === 0 ? 1 : 0; b[36] = 1;
  return buildFrame(MISSION_ITEM_INT, new Uint8Array(b));
}

// ── Parse frames, verifying CRC ──────────────────────────────────────
function* frames(buf) {
  let i = 0;
  while (i < buf.length) {
    if (buf[i] !== 0xFD) { i++; continue; }
    if (i + 12 > buf.length) break;
    const len = buf[i + 1];
    if (i + 12 + len > buf.length) break;
    const msgId = buf[i + 7] | (buf[i + 8] << 8) | (buf[i + 9] << 16);
    const payload = buf.subarray(i + 10, i + 10 + len);
    const got = buf.readUInt16LE(i + 10 + len);
    const crcIn = Buffer.concat([buf.subarray(i + 1, i + 10), payload,
                                 Buffer.from([CRC_EXTRA[msgId] ?? 0])]);
    if (crc16mcrf4xx(crcIn) !== got) { i++; continue; }   // not our frame
    yield {msgId, payload};
    i += 12 + len;
  }
}

const port = parseInt(process.argv[2], 10);
const sock = net.createConnection({host: '127.0.0.1', port});
let buf = Buffer.alloc(0);
let phase = 'upload';
let downloaded = [];
let expected = 0;
let done = false;

function finish(result) {
  if (done) return;
  done = true;
  console.log(JSON.stringify(result));
  sock.end();
  process.exit(0);
}

setTimeout(() => finish({error: 'timeout', phase, downloaded: downloaded.length}), 15000);

sock.on('connect', () => sock.write(Buffer.from(missionCount(PLAN.length))));

sock.on('data', chunk => {
  buf = Buffer.concat([buf, chunk]);
  let consumed = 0;
  for (const {msgId, payload} of frames(buf)) {
    consumed = buf.length;
    if (phase === 'upload') {
      if (msgId === MISSION_REQUEST_INT) {
        const seq = payload.readUInt16LE(0);
        sock.write(Buffer.from(missionItemInt(seq, PLAN[seq])));
      } else if (msgId === MISSION_ACK) {
        if (payload[2] !== 0) return finish({error: `upload rejected ${payload[2]}`});
        phase = 'download';
        sock.write(Buffer.from(buildFrame(MISSION_REQUEST_LIST,
          new Uint8Array([TARGET_SYSTEM, TARGET_COMPONENT, 0]))));
      }
    } else if (phase === 'download') {
      if (msgId === MISSION_COUNT) {
        expected = payload.readUInt16LE(0);
        if (expected === 0) return finish({error: 'vehicle reports no mission'});
        sock.write(Buffer.from(missionRequestInt(0)));
      } else if (msgId === MISSION_ITEM_INT) {
        const seq = payload.readUInt16LE(28);
        if (seq !== downloaded.length) continue;
        downloaded.push({
          lat: payload.readInt32LE(16) / 1e7,
          lon: payload.readInt32LE(20) / 1e7,
          alt: payload.readFloatLE(24),
          command: payload.readUInt16LE(30),
        });
        if (downloaded.length < expected) {
          sock.write(Buffer.from(missionRequestInt(downloaded.length)));
        } else {
          const match = PLAN.every((p, i) => {
            const d = downloaded[i];
            return d && d.command === p.command
              && Math.abs(d.lat - p.lat) < 1e-6
              && Math.abs(d.lon - p.lon) < 1e-6
              && Math.abs(d.alt - p.alt) < 0.01;
          });
          return finish({uploaded: PLAN.length, downloaded: downloaded.length, match});
        }
      }
    }
  }
  if (consumed) buf = Buffer.alloc(0);
});

sock.on('error', e => finish({error: e.message}));
