/* SavePulse · 3D stage for the hero + card sections.
   Renders the Blender `card` model (parts: card, chip, ring; materials: card, chip, edge, ring)
   on a sticky canvas. Until models/card.js has loaded, a primitive stand-in in the same colours is shown.
   window.OLOrbit.S is the state GSAP scrubs: rotY (rad), scale, y (scene units), edge (0..1). */
(function () {
  var C = { red: '#7A0A16', blush: '#FFE4E6', rose: '#FF8A94', maroon: '#2A040A', white: '#FFFFFF', glow: '#B81626', silver: '#E9E6E7' };
  var S = { rotY: -2.244, scale: 1.3, y: -0.48, edge: 0, glow: 1 };
  var api = { S: S, ready: false, render: function () {} };
  window.OLOrbit = api;

  var canvas = document.getElementById('gl');
  if (!canvas || !window.THREE) return;
  var renderer;
  try {
    renderer = new THREE.WebGLRenderer({ canvas: canvas, antialias: true, alpha: true, powerPreference: 'high-performance' });
  } catch (e) { canvas.style.display = 'none'; return; }
  if (!renderer || !renderer.getContext()) { canvas.style.display = 'none'; return; }

  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches || /[?&]static/.test(location.search);
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1;
  renderer.setClearColor(0x000000, 0);

  var scene = new THREE.Scene();
  var camera = new THREE.PerspectiveCamera(30, 1, 0.1, 100);
  var LOOK_Y = -0.2;
  camera.position.set(0, LOOK_Y, 7.5);
  camera.lookAt(0, LOOK_Y, 0);

  try { scene.environment = LPSModel.env(renderer, { top: C.white, bottom: C.red, key: C.blush }); } catch (e) {}
  var key = new THREE.DirectionalLight(0xffffff, 2.2); key.position.set(3, 5, 4); scene.add(key);
  var rim = new THREE.DirectionalLight(new THREE.Color(C.rose), 1.2); rim.position.set(-4, -1, -3); scene.add(rim);
  scene.add(new THREE.AmbientLight(0xffffff, 0.25));

  // soft blush glow disc behind the card (canvas texture, works on file://); opacity = S.glow
  var gc = document.createElement('canvas'); gc.width = gc.height = 256;
  var gx = gc.getContext('2d'), grd = gx.createRadialGradient(128, 128, 0, 128, 128, 128);
  grd.addColorStop(0, 'rgba(255, 228, 230, 1)'); grd.addColorStop(0.45, 'rgba(255, 228, 230, .55)'); grd.addColorStop(1, 'rgba(255, 228, 230, 0)');
  gx.fillStyle = grd; gx.fillRect(0, 0, 256, 256);
  var gtex = new THREE.CanvasTexture(gc); gtex.colorSpace = THREE.SRGBColorSpace;
  var glow = new THREE.Mesh(new THREE.PlaneGeometry(5.2, 5.2), new THREE.MeshBasicMaterial({ map: gtex, transparent: true, depthWrite: false, toneMapped: false }));
  glow.position.z = -2.2; scene.add(glow);

  var holder = new THREE.Group(); scene.add(holder);   // y + scale + pointer tilt
  var spin = new THREE.Group(); holder.add(spin);      // rotY
  var current = null, ring = null, ringAxis = new THREE.Vector3(0.1977, 0.9303, 0.309).normalize(), edgeMat = null;

  function centre(obj) {
    var box = new THREE.Box3().setFromObject(obj), c = new THREE.Vector3();
    box.getCenter(c); obj.position.sub(c);
  }

  function standIn() {
    var g = new THREE.Group();
    var w = 1.6, h = 1.0, r = 0.09, sh = new THREE.Shape();
    sh.moveTo(-w / 2 + r, -h / 2); sh.lineTo(w / 2 - r, -h / 2); sh.quadraticCurveTo(w / 2, -h / 2, w / 2, -h / 2 + r);
    sh.lineTo(w / 2, h / 2 - r); sh.quadraticCurveTo(w / 2, h / 2, w / 2 - r, h / 2); sh.lineTo(-w / 2 + r, h / 2);
    sh.quadraticCurveTo(-w / 2, h / 2, -w / 2, h / 2 - r); sh.lineTo(-w / 2, -h / 2 + r); sh.quadraticCurveTo(-w / 2, -h / 2, -w / 2 + r, -h / 2);
    var body = new THREE.Mesh(new THREE.ExtrudeGeometry(sh, { depth: 0.04, bevelEnabled: true, bevelSize: 0.012, bevelThickness: 0.012, bevelSegments: 3, curveSegments: 10 }),
      new THREE.MeshPhysicalMaterial({ color: C.maroon, metalness: 0.6, roughness: 0.3, clearcoat: 0.6 }));
    body.position.z = -0.02; g.add(body);
    edgeMat = new THREE.MeshStandardMaterial({ color: C.glow, emissive: new THREE.Color(C.glow), emissiveIntensity: 0.8 });
    var edge = new THREE.Mesh(new THREE.BoxGeometry(w * 0.98, 0.012, 0.062), edgeMat); edge.position.y = -h / 2 + 0.006; g.add(edge);
    var chip = new THREE.Mesh(new THREE.BoxGeometry(0.22, 0.17, 0.02), new THREE.MeshStandardMaterial({ color: C.silver, metalness: 1, roughness: 0.22 }));
    chip.position.set(-0.45, 0.08, 0.04); g.add(chip);
    var rg = new THREE.Group();
    var tor = new THREE.Mesh(new THREE.TorusGeometry(1.0, 0.022, 16, 120), new THREE.MeshStandardMaterial({ color: C.white, metalness: 0.25, roughness: 0.3 }));
    tor.rotation.x = Math.PI / 2 - 0.314; tor.rotation.y = 0.21; rg.add(tor);
    g.add(rg); ring = rg;
    return g;
  }

  function useModel(g) {
    if (current) spin.remove(current);
    current = g; spin.add(g);
  }

  function tryModel() {
    if (!window.LPSModel) return false;
    var g = LPSModel.build('card', { material: 'physical', override: { card: { color: C.maroon, roughness: 0.3 }, edge: { color: C.glow, emissive: C.glow, emissiveIntensity: 0.8 }, chip: { color: C.silver }, ring: { color: C.white } } });
    if (!g) return false;
    LPSModel.fit(g, 2);
    var wrap = new THREE.Group(); wrap.add(g); centre(g);
    ring = g.userData.parts.ring || null;
    edgeMat = g.userData.materials.edge || null;
    useModel(wrap);
    api.ready = true;
    return true;
  }

  useModel(standIn());
  if (!tryModel() && window.LPSModel) {
    LPSModel.ready('card', function (d) { if (d && tryModel()) api.render(); });
  }

  // sizing
  var mobileK = 1;
  function resize() {
    var w = canvas.clientWidth || window.innerWidth, h = canvas.clientHeight || window.innerHeight;
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.setSize(w, h, false);
    camera.aspect = w / h; camera.updateProjectionMatrix();
    var visW = 2 * 7.5 * Math.tan(15 * Math.PI / 180) * camera.aspect;
    mobileK = Math.min(1, visW / 2.6 * 0.85);
    api.render();
  }

  // pointer tilt
  var px = 0, py = 0, tx = 0, ty = 0;
  window.addEventListener('pointermove', function (e) {
    tx = (e.clientX / window.innerWidth - 0.5) * 2; ty = (e.clientY / window.innerHeight - 0.5) * 2;
  }, { passive: true });

  var t0 = performance.now(), ringA = 0, lastT = t0;
  function frame(now) {
    var t = (now - t0) / 1000, dt = Math.min(0.05, (now - lastT) / 1000); lastT = now;
    var idle = reduce ? 0 : 1;
    px += (tx - px) * 0.06; py += (ty - py) * 0.06;
    holder.position.y = S.y * (mobileK < 1 ? 0.85 : 1) + Math.sin(t * 0.9) * 0.04 * idle;
    holder.scale.setScalar(S.scale * mobileK);
    holder.rotation.x = (py * 0.12 + Math.sin(t * 0.6) * 0.05) * idle;
    holder.rotation.z = (-px * 0.05) * idle;
    spin.rotation.y = S.rotY + px * 0.18 * idle;
    if (ring) {
      ringA += dt * 0.7 * idle;
      if (api.ready) ring.quaternion.setFromAxisAngle(ringAxis, ringA);
      else ring.rotation.y = ringA;
    }
    glow.position.y = holder.position.y; glow.scale.setScalar(Math.max(0.4, mobileK));
    glow.material.opacity = S.glow; glow.visible = S.glow > 0.002;
    if (edgeMat) edgeMat.emissiveIntensity = 0.35 + S.edge * 0.85;
    renderer.render(scene, camera);
  }
  api.render = function () { frame(performance.now()); };
  /* still frame of a given pose, cropped around the card, drawn into a 2D canvas (used in calm mode) */
  api.still = function (pose, target) {
    var keep = { rotY: S.rotY, scale: S.scale, y: S.y, edge: S.edge, glow: S.glow };
    Object.assign(S, pose); frame(performance.now());
    var cw = canvas.width, ch = canvas.height, sw = Math.round(Math.min(cw, ch * 1.3) * 0.62), sh = Math.round(sw * 0.62);
    target.width = sw; target.height = sh;
    try { var c2 = target.getContext('2d'); c2.clearRect(0, 0, sw, sh); c2.drawImage(canvas, (cw - sw) / 2, ch / 2 - sh / 2 - (LOOK_Y * -1) / (2 * 7.5 * Math.tan(15 * Math.PI / 180)) * ch, sw, sh, 0, 0, sw, sh); } catch (e) {}
    Object.assign(S, keep); frame(performance.now());
  };

  var visible = true, raf = 0;
  /* speed-test copy: until the visitor first scrolls, moves the pointer, touches or presses a key, draw single still
     frames only (on load, on resize, on model load, on scroll scrub). The continuous idle float starts on that first
     interaction. Everything else is unchanged. */
  var awake = !!window.OL_INTERACTED;
  function wake() { if (awake) return; awake = true; WAKE.forEach(function (e) { window.removeEventListener(e, wake, true); }); start(); }
  var WAKE = ['wheel', 'pointermove', 'pointerdown', 'touchstart', 'keydown'];
  if (!awake) WAKE.forEach(function (e) { window.addEventListener(e, wake, { capture: true, passive: true }); });
  function loop(now) { raf = 0; if (!visible || reduce) return; frame(now); raf = requestAnimationFrame(loop); }
  var stillRaf = 0;
  function requestStill() { if (stillRaf) return; stillRaf = requestAnimationFrame(function () { stillRaf = 0; if (!awake || reduce) frame(performance.now()); }); }
  function start() { if (!awake) { requestStill(); return; } if (!raf && !reduce) raf = requestAnimationFrame(loop); }
  if ('IntersectionObserver' in window) {
    new IntersectionObserver(function (en) { visible = en[0].isIntersecting; if (visible) start(); }, { rootMargin: '100px' }).observe(document.getElementById('stage'));
  }
  window.addEventListener('resize', resize);
  resize();
  start();
  api.onScrub = function () { if (reduce) api.render(); else if (!awake) requestStill(); };
})();
