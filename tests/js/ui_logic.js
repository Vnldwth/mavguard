// Drive the real UI logic out of index.html against a stub DOM.
//
// The protocol side is covered end to end elsewhere; this is the half that
// isn't — the browser deciding what it may do with what the broker told it.
// A backend that answers correctly and a UI that stays locked look identical
// to whoever is trying to fly.
//
// Usage: node ui_logic.js   → prints JSON [{name, pass, detail}]

const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(
  path.join(__dirname, '..', '..', 'mavguard', 'ui', 'index.html'), 'utf8');
const script = html.split('<script>')[1].split('</script>')[0];

// ── Minimal DOM ──────────────────────────────────────────────────────
// Every id the page uses, backed by an object recording what the UI does
// to it. Enough that the real functions run unmodified.

const ids = [...html.matchAll(/id="([^"]+)"/g)].map(m => m[1]);

function makeEl(id) {
  return {
    id, _cls: '', textContent: '', innerHTML: '', value: '',
    hidden: false, disabled: false, checked: false, title: '',
    offsetWidth: 0, offsetHeight: 0,
    style: {_p: {}, setProperty(k, v) { this._p[k] = v; },
            getPropertyValue(k) { return this._p[k] ?? ''; },
            removeProperty(k) { delete this._p[k]; }},
    dataset: {}, children: [], scrollTop: 0, scrollHeight: 0,
    get className() { return this._cls; },
    set className(v) { this._cls = v; },
    classList: {
      _o: null,
      add(c) { const e = this._o; if (!e._cls.split(' ').includes(c)) e._cls = (e._cls + ' ' + c).trim(); },
      remove(c) { const e = this._o; e._cls = e._cls.split(' ').filter(x => x && x !== c).join(' '); },
      toggle(c, on) { on === undefined ? (this.contains(c) ? this.remove(c) : this.add(c)) : (on ? this.add(c) : this.remove(c)); },
      contains(c) { return this._o._cls.split(' ').includes(c); },
    },
    addEventListener() {}, removeEventListener() {},
    appendChild(c) { this.children.push(c); }, removeChild() {},
    querySelector() { return makeEl('x'); },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return {width: 800, height: 600, left: 0, top: 0}; },
    focus() {},
  };
}

const registry = {};
for (const id of new Set(ids)) {
  registry[id] = makeEl(id);
  registry[id].classList._o = registry[id];
}

// Mode buttons carry data-mode; the deck reads them to highlight the mode.
const modeButtons = [...html.matchAll(/data-mode="(\d+)"/g)].map(m => {
  const el = makeEl('mode-' + m[1]);
  el.classList._o = el;
  el.dataset.mode = m[1];
  return el;
});

const canvasHandlers = {};
const canvasStub = {
  width: 0, height: 0, style: {}, classList: makeEl('c').classList,
  parentElement: {getBoundingClientRect: () => ({width: 800, height: 600})},
  getContext: () => new Proxy({}, {get: () => () => {}}),
  addEventListener(type, fn) { (canvasHandlers[type] ||= []).push(fn); },
  getBoundingClientRect() { return {width: 800, height: 600, left: 0, top: 0}; },
};
function fireCanvas(type, ev = {}) {
  (canvasHandlers[type] || []).forEach(fn => fn({
    preventDefault() {}, button: 0, clientX: 0, clientY: 0, ...ev,
  }));
}
canvasStub.classList._o = makeEl('c');
registry['map'] = canvasStub;

global.document = {
  getElementById: id => registry[id] || (registry[id] = (() => {
    const e = makeEl(id); e.classList._o = e; return e;
  })()),
  querySelector: sel => sel.includes('logo') ? makeEl('logo-span') : makeEl('q'),
  querySelectorAll: sel => sel.includes('data-mode') ? modeButtons
                          : sel.includes('layer-btn') ? [] : [],
  // esc() escapes by round-tripping through textContent -> innerHTML, so
  // the stub has to link them or every escaped name renders empty.
  createElement: () => {
    const e = makeEl('created');
    e.classList._o = e;
    let text = '';
    Object.defineProperty(e, 'textContent', {
      get: () => text,
      set: v => {
        text = String(v);
        e.innerHTML = text.replace(/&/g, '&amp;').replace(/</g, '&lt;')
                          .replace(/>/g, '&gt;');
      },
    });
    return e;
  },
  body: {appendChild() {}, removeChild() {}},
  addEventListener() {},
  activeElement: null,
};
global.window = {addEventListener() {}, open() {}, location: {}};
global.location = {protocol: 'https:', hostname: 'hub.example', port: '',
                   origin: 'https://hub.example', pathname: '/', search: ''};
global.localStorage = {_d: {}, getItem(k) { return this._d[k] ?? null; },
                       setItem(k, v) { this._d[k] = String(v); },
                       removeItem(k) { delete this._d[k]; }};
global.sessionStorage = {...global.localStorage, _d: {}};
global.devicePixelRatio = 1;
global.setInterval = () => 0;   // the page's expiry ticker
global.requestAnimationFrame = () => 0;
global.cancelAnimationFrame = () => {};
global.fetch = async () => ({ok: false, json: async () => ({})});
global.history = {replaceState() {}};
global.Image = class { set src(_) {} };
global.TextDecoder = require('util').TextDecoder;
global.TextEncoder = require('util').TextEncoder;
global.crypto = require('crypto').webcrypto;
global.btoa = s => Buffer.from(s, 'binary').toString('base64');
global.atob = s => Buffer.from(s, 'base64').toString('binary');

// A WebSocket that records what was sent instead of dialling anything.
const sent = {mav: [], ctl: []};
global.WebSocket = class {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this._kind = url.includes('/mavlink') ? 'mav'
               : url.includes('/control') ? 'ctl' : 'hub';
    setTimeout(() => this.onopen && this.onopen(), 0);
  }
  send(d) { sent[this._kind] ? sent[this._kind].push(d) : null; }
  close() { this.readyState = 3; this.onclose && this.onclose(); }
};

// ── Load the page's script ───────────────────────────────────────────
// Strip the bootstrap at the very end so nothing auto-connects.
const body = script
  .replace(/^\(function bindArmHold\(\)[\s\S]*?\}\)\(\);$/m, '')
  .replace(/^detectMode\(\);$/m, '')
  .replace(/^updateDeck\(\);$/m, '')
  .replace(/^setTileLayer\(tileLayer\);$/m, '');

const UI = new Function(body + `
  return {
    get myRole(){return myRole}, set myRole(v){myRole=v},
    get myClientId(){return myClientId}, set myClientId(v){myClientId=v},
    get connected(){return connected}, set connected(v){connected=v},
    get ownershipState(){return ownershipState}, set ownershipState(v){ownershipState=v},
    get appMode(){return appMode}, set appMode(v){appMode=v},
    get hubState(){return hubState}, set hubState(v){hubState=v},
    get roster(){return roster}, set roster(v){roster=v},
    renderRoster,
    get authConfig(){return authConfig}, set authConfig(v){authConfig=v},
    get identity(){return identity}, set identity(v){identity=v},
    get state(){return state},
    get wsCtrl(){return wsCtrl}, set wsCtrl(v){wsCtrl=v},
    get wsMav(){return wsMav}, set wsMav(v){wsMav=v},
    get mission(){return mission}, set mission(v){mission=v},
    drawMap, addWaypoint,
    handleControlMsg, iOwnVehicle, updateDeck, enableButtons, renderRole,
    setMode, doTakeoff, sendCtrl, updateOwnershipUI,
  };
`)();

// ── Checks ───────────────────────────────────────────────────────────

const out = [];
const ok = (name, cond, detail = '') => out.push({name, pass: !!cond, detail: String(detail)});

function connectAs(role, clientId = 'webui-op-1') {
  UI.connected = true;
  UI.myClientId = clientId;
  UI.wsCtrl = new global.WebSocket('wss://hub.example/device/d/control');
  UI.wsMav = new global.WebSocket('wss://hub.example/device/d/mavlink');
  UI.ownershipState = {status: 'unowned', owner: null};
  UI.handleControlMsg({op: 'ack', ref: 'identify', result: 'ok',
                       client_id: clientId, role});
}

// 1. A pilot's Claim button must be usable.
connectAs('pilot');
ok('role recorded from identify', UI.myRole === 'pilot', UI.myRole);
ok('claim button enabled for a pilot',
   document.getElementById('btn-claim').disabled === false,
   `disabled=${document.getElementById('btn-claim').disabled}`);
ok('claim button disabled for an observer', (() => {
  connectAs('observer');
  return document.getElementById('btn-claim').disabled === true;
})());

// 2. Claiming must unlock the flight deck.
connectAs('pilot');
UI.handleControlMsg({op: 'ack', ref: 'claim', result: 'ok',
                     status: 'owned', owner: 'webui-op-1'});
ok('ownership recorded from the claim ack',
   UI.ownershipState.owner === 'webui-op-1',
   JSON.stringify(UI.ownershipState));
ok('iOwnVehicle() true after claiming', UI.iOwnVehicle() === true,
   `connected=${UI.connected} state=${JSON.stringify(UI.ownershipState)} id=${UI.myClientId}`);
UI.updateDeck();
ok('flight deck unlocked after claiming',
   !document.getElementById('deck').classList.contains('locked'),
   document.getElementById('deck').className);

// 3. The status message the UI polls must keep it unlocked.
UI.handleControlMsg({op: 'status', status: 'owned', owner: 'webui-op-1',
                     clients: {'webui-op-1': {role: 'pilot', name: 'Op'}}});
ok('status keeps ownership', UI.iOwnVehicle() === true,
   JSON.stringify(UI.ownershipState));
UI.updateDeck();
ok('deck still unlocked after a status poll',
   !document.getElementById('deck').classList.contains('locked'));

// 4. Someone else owning it must lock the deck.
UI.handleControlMsg({op: 'status', status: 'owned', owner: 'someone-else'});
UI.updateDeck();
ok('deck locks when another operator owns it',
   document.getElementById('deck').classList.contains('locked'));
ok('lock message names the holder',
   /someone-else/.test(document.getElementById('deck-lock').textContent),
   document.getElementById('deck-lock').textContent);

// 5. Takeoff must be possible once owned and armed.
connectAs('pilot');
UI.handleControlMsg({op: 'ack', ref: 'claim', result: 'ok',
                     status: 'owned', owner: 'webui-op-1'});
UI.state.armed = true;
UI.state.alt_agl = 0;
UI.updateDeck();
ok('takeoff enabled when owned, armed, on the ground',
   document.getElementById('btn-takeoff').disabled === false,
   `disabled=${document.getElementById('btn-takeoff').disabled}`);

sent.mav.length = 0;
UI.doTakeoff();
ok('takeoff actually sends a frame', sent.mav.length === 1,
   `frames=${sent.mav.length}`);
if (sent.mav.length) {
  const f = new Uint8Array(sent.mav[0]);
  const dv = new DataView(f.buffer, f.byteOffset);
  ok('takeoff frame is COMMAND_LONG', f[7] === 76, `msgid=${f[7]}`);
  ok('takeoff frame carries MAV_CMD_NAV_TAKEOFF',
     dv.getUint16(10 + 28, true) === 22, `cmd=${dv.getUint16(10 + 28, true)}`);
}

UI.state.alt_agl = 30;
UI.updateDeck();
ok('takeoff disabled once airborne',
   document.getElementById('btn-takeoff').disabled === true);

// 6. Mode changes should send too.
sent.mav.length = 0;
UI.setMode(6);
ok('mode change sends a frame', sent.mav.length === 1);

// 7. An unowned vehicle must not accept deck commands.
UI.handleControlMsg({op: 'status', status: 'unowned', owner: null});
sent.mav.length = 0;
UI.setMode(5);
UI.doTakeoff();
ok('deck commands suppressed when not owned', sent.mav.length === 0,
   `frames=${sent.mav.length}`);

// 8. Identify being refused must not leave a stale pilot role.
connectAs('pilot');
UI.authConfig = {required: true};
UI.identity = {token: 'x', expires_at: Date.now() / 1000 + 999, name: 'op'};
UI.handleControlMsg({op: 'ack', ref: 'identify', result: 'error',
                     reason: 'auth failed'});
ok('rejected identify does not leave a pilot role', UI.myRole !== 'pilot',
   UI.myRole);

// 9. A disconnected control channel must say so, not fail silently.
connectAs('pilot');
UI.wsCtrl = null;
const before = document.getElementById('event-log').innerHTML;
const okSend = UI.sendCtrl('claim');
ok('sendCtrl reports failure rather than returning silently',
   okSend === false, `returned ${okSend}`);
ok('a failed control action is logged',
   document.getElementById('event-log').innerHTML !== before,
   'event log unchanged');

// 10. Disconnecting must drop the role and lock the deck.
connectAs('pilot');
UI.handleControlMsg({op: 'ack', ref: 'claim', result: 'ok',
                     status: 'owned', owner: 'webui-op-1'});
ok('owns before disconnect', UI.iOwnVehicle() === true);
UI.wsMav = null; UI.wsCtrl = null;
UI.connected = false;
UI.myRole = 'observer';
UI.ownershipState = {status: 'unowned', owner: null};
UI.renderRole(); UI.updateDeck();
ok('deck locks after disconnect',
   document.getElementById('deck').classList.contains('locked'));
ok('claim disabled after disconnect',
   document.getElementById('btn-claim').disabled === true);

// 11. Takeoff must explain why it is unavailable.
connectAs('pilot');
UI.handleControlMsg({op: 'ack', ref: 'claim', result: 'ok',
                     status: 'owned', owner: 'webui-op-1'});
UI.state.armed = false; UI.state.alt_agl = 0;
UI.updateDeck();
ok('disarmed: takeoff explains it needs arming',
   /arm/i.test(document.getElementById('btn-takeoff').title),
   document.getElementById('btn-takeoff').title);

UI.state.armed = true; UI.state.alt_agl = 50;
UI.updateDeck();
ok('airborne: takeoff explains the aircraft is already flying',
   /airborne/i.test(document.getElementById('btn-takeoff').title),
   document.getElementById('btn-takeoff').title);
ok('airborne: takeoff button relabelled',
   document.getElementById('btn-takeoff').textContent === 'In flight',
   document.getElementById('btn-takeoff').textContent);

UI.state.alt_agl = 0;
UI.updateDeck();
ok('on the ground and armed: takeoff offered',
   document.getElementById('btn-takeoff').disabled === false);

// 12. An empty device list must always say why.
//     Every reason looked identical: a blank panel, which reads as broken.
const listHtml = () => document.getElementById('device-list').innerHTML;

UI.hubState = 'blocked'; UI.roster = [];
UI.renderRoster();
ok('empty roster explains a missing sign-in', /sign in/i.test(listHtml()), listHtml().slice(0, 90));

UI.hubState = 'connecting';
UI.renderRoster();
ok('empty roster explains it is still connecting',
   /connecting/i.test(listHtml()), listHtml().slice(0, 90));

UI.hubState = 'down';
UI.renderRoster();
ok('empty roster explains an unreachable hub',
   /cannot reach/i.test(listHtml()), listHtml().slice(0, 90));

UI.hubState = 'open';
UI.renderRoster();
ok('empty roster explains there are genuinely no devices',
   /no devices/i.test(listHtml()), listHtml().slice(0, 90));

ok('every empty state says something', (() => {
  for (const s of ['idle', 'blocked', 'connecting', 'down', 'open']) {
    UI.hubState = s; UI.roster = []; UI.renderRoster();
    if (!listHtml() || listHtml().length < 20) return false;
  }
  return true;
})());

// And a populated roster still renders devices.
UI.hubState = 'open';
UI.roster = [{id: 'bench-a', name: 'Bench A', host: '10.0.0.5', port: 5760,
              attach: 'dial', enabled: true,
              session: {state: 'connected', uptime_s: 30, subscribers: 0,
                        telemetry_ok: true, vehicle: {armed: false, mode: 'LOITER'}}}];
UI.renderRoster();
ok('devices render when present', /Bench A/.test(listHtml()), listHtml().slice(0, 90));

// A connected link with a silent vehicle must not read as healthy.
UI.roster[0].session.telemetry_ok = false;
UI.roster[0].session.vehicle_silent_s = 12;
UI.renderRoster();
ok('a silent vehicle is called out', /no telemetry|silent/i.test(listHtml()),
   listHtml().slice(0, 200));

// 13. Long-press to drop a waypoint.
UI.appMode = 'hub';
UI.state.lat = 33.4445; UI.state.lon = -117.5843;
UI.mission = [];
UI.drawMap();                       // establishes the projection

const wpBefore = UI.mission.length;
fireCanvas('mousedown', {clientX: 400, clientY: 300});
ok('a press alone drops nothing yet', UI.mission.length === wpBefore,
   `mission=${UI.mission.length}`);
fireCanvas('mouseup', {});   // release, or the hold would fire later

// Movement means the user is panning, not placing.
fireCanvas('mousedown', {clientX: 400, clientY: 300});
fireCanvas('mousemove', {clientX: 460, clientY: 340});
fireCanvas('mouseup', {});
ok('a press that moves does not drop a point', UI.mission.length === wpBefore,
   `mission=${UI.mission.length}`);

// Releasing early cancels.
fireCanvas('mousedown', {clientX: 400, clientY: 300});
fireCanvas('mouseup', {});
ok('a short press does not drop a point', UI.mission.length === wpBefore);

ok('the canvas suppresses the OS context menu',
   (canvasHandlers['contextmenu'] || []).length > 0);
ok('touch is wired as well as mouse',
   (canvasHandlers['touchstart'] || []).length > 0 &&
   (canvasHandlers['touchend'] || []).length > 0);

// The positive case needs the hold to actually elapse.
const sleep = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  UI.mission = [];
  fireCanvas('mousedown', {clientX: 400, clientY: 300});
  await sleep(750);
  ok('a completed long-press drops a waypoint', UI.mission.length === 1,
     `mission=${UI.mission.length}`);
  if (UI.mission.length) {
    const wp = UI.mission[0];
    ok('the waypoint lands near the vehicle',
       Math.abs(wp.lat - 33.4445) < 0.05 && Math.abs(wp.lon + 117.5843) < 0.05,
       `${wp.lat}, ${wp.lon}`);
    ok('the waypoint defaults to NAV_WAYPOINT with an altitude',
       wp.command === 16 && wp.alt > 0, `cmd=${wp.command} alt=${wp.alt}`);
  }

  // A second hold appends rather than replacing.
  fireCanvas('mousedown', {clientX: 500, clientY: 350});
  await sleep(750);
  ok('holds accumulate into a plan', UI.mission.length === 2,
     `mission=${UI.mission.length}`);

  // Releasing after it has fired must not drop a second one.
  fireCanvas('mouseup', {});
  ok('releasing after the drop adds nothing more', UI.mission.length === 2);

  console.log(JSON.stringify(out));
  // The page sets a session-expiry interval that would keep node alive.
  process.exit(0);
})();
