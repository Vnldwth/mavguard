// Verify the UI's Web Mercator projection against known reference values.
// If this drifts, the aircraft renders in the wrong place on the imagery —
// which looks plausible and is completely wrong.
const fs = require('fs'), path = require('path');
const html = fs.readFileSync(
  path.join(__dirname, '..', '..', 'mavguard', 'ui', 'index.html'), 'utf8');
const script = html.split('<script>')[1].split('</script>')[0];
const block = script.slice(script.indexOf('const TILE_SIZE = 256'),
                           script.indexOf('function drawMap()'));
const M = new Function(block +
  '\nreturn {lonToWorldX, latToWorldY, worldXToLon, worldYToLat, metresPerPixel, TILE_SIZE};')();

const out = [];
const ok = (name, cond, detail) => out.push({name, pass: !!cond, detail});

// Null Island sits at the centre of the world at every zoom.
for (const z of [0, 5, 12, 19]) {
  const n = 256 * Math.pow(2, z);
  ok(`origin centre z${z}`,
     Math.abs(M.lonToWorldX(0, z) - n / 2) < 1e-6 &&
     Math.abs(M.latToWorldY(0, z) - n / 2) < 1e-6);
}

// Round-trip a spread of real coordinates.
const pts = [[33.4445, -117.5843], [51.4778, -0.0015], [-33.8568, 151.2153],
             [64.1466, -21.9426], [-54.8019, -68.3030]];
for (const [lat, lon] of pts) {
  for (const z of [10, 16, 19]) {
    const x = M.lonToWorldX(lon, z), y = M.latToWorldY(lat, z);
    const dlat = Math.abs(M.worldYToLat(y, z) - lat);
    const dlon = Math.abs(M.worldXToLon(x, z) - lon);
    ok(`round-trip ${lat},${lon} z${z}`, dlat < 1e-9 && dlon < 1e-9,
       `dlat=${dlat} dlon=${dlon}`);
  }
}

// Known tile: default simulation location at z=16 should land in a specific tile.
const z = 16, lat = 33.4445, lon = -117.5843;
const tx = Math.floor(M.lonToWorldX(lon, z) / 256);
const ty = Math.floor(M.latToWorldY(lat, z) / 256);
ok('park tile in range', tx > 0 && tx < (1 << z) && ty > 0 && ty < (1 << z),
   `tile ${tx},${ty}`);

// Latitude must increase downward in screen space (y grows southward).
ok('y increases southward', M.latToWorldY(40, 12) < M.latToWorldY(30, 12));
// Longitude increases eastward.
ok('x increases eastward', M.lonToWorldX(-100, 12) < M.lonToWorldX(-90, 12));

// Scale: ~156543 m/px at the equator, z0; halves each zoom level.
ok('equator scale z0', Math.abs(M.metresPerPixel(0, 0) - 156543.034) < 0.01,
   String(M.metresPerPixel(0, 0)));
ok('scale halves per zoom',
   Math.abs(M.metresPerPixel(0, 1) * 2 - M.metresPerPixel(0, 0)) < 1e-6);
// At the park's latitude a z19 pixel is a few tens of centimetres.
const mpp = M.metresPerPixel(33.4445, 19);
ok('z19 sub-metre', mpp > 0.1 && mpp < 0.5, `${mpp.toFixed(3)} m/px`);

// Poles must clamp rather than produce Infinity.
ok('north pole finite', Number.isFinite(M.latToWorldY(90, 10)));
ok('south pole finite', Number.isFinite(M.latToWorldY(-90, 10)));

console.log(JSON.stringify(out));
