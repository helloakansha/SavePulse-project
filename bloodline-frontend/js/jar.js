/* Blood bag (page signature).
   A small blood bag on a canvas that fills with red cells as the page is scrolled.
   Physics-lite: Verlet integration, gravity, bag walls + floor, circle-circle push-apart (4 relax passes).
   0 -> 46 cells across the whole scroll, one per donor; the label sums each donor's 350 or 450 ml to 18.30 L. */
(function () {
  var TOKENS = { red: '#7A0A16', deep: '#58060F', rose: '#FF8A94', blush: '#FFE4E6', white: '#FFFFFF', black: '#140306' };
  var MAX = 46; // donors
  var W = 64, H = 80; // design units
  var L = 9.5, R = 54.5, FLOOR = 73.5, TOP = 14, RAD = 3.7;

  var canvas = document.getElementById('jarCanvas');
  var btn = document.getElementById('jar');
  if (!canvas || !btn) return;
  var ctx = canvas.getContext('2d');
  var totalEl = document.getElementById('jarTotal'), countEl = document.getElementById('jarCount');
  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches || /[?&]static/.test(location.search);

  // deterministic donations: every donor gives 350 or 450 ml (46 donors, 18,300 ml in all)
  var amounts = (function () {
    var seed = 11, out = [];
    function rnd() { seed = (seed * 16807) % 2147483647; return seed / 2147483647; }
    for (var i = 0; i < MAX; i++) out.push(rnd() < 0.5 ? 350 : 450);
    var sum = out.reduce(function (a, b) { return a + b; }, 0), k = 0;
    while (sum !== 18300 && k < MAX) { if (sum < 18300 && out[k] === 350) { out[k] = 450; sum += 100; } else if (sum > 18300 && out[k] === 450) { out[k] = 350; sum -= 100; } k++; }
    return out;
  })();
  var palette = [TOKENS.red, TOKENS.deep, TOKENS.rose, TOKENS.red];

  var coins = [], target = 0, running = false, last = 0, spawnT = 0, still = 0, dpr = 1, scale = 1;

  function size() {
    var r = canvas.getBoundingClientRect();
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.max(1, Math.round(r.width * dpr));
    canvas.height = Math.max(1, Math.round(r.height * dpr));
    scale = r.width / W;
    draw();
  }

  function addCoin() {
    var i = coins.length;
    var x = L + RAD + Math.random() * (R - L - RAD * 2);
    var y = TOP - 4 - Math.random() * 6;
    coins.push({ x: x, y: y, px: x - (Math.random() - .5) * .6, py: y, c: palette[i % 4], a: amounts[i], born: performance.now() });
  }

  function physics(dt) {
    var g = 260, damp = 0.985, moved = 0, i, j, c;
    var dt2 = dt * dt;
    for (i = 0; i < coins.length; i++) {
      c = coins[i];
      var vx = (c.x - c.px) * damp, vy = (c.y - c.py) * damp;
      c.px = c.x; c.py = c.y;
      c.x += vx; c.y += vy + g * dt2;
    }
    for (var it = 0; it < 4; it++) {
      for (i = 0; i < coins.length; i++) {
        c = coins[i];
        for (j = i + 1; j < coins.length; j++) {
          var d = coins[j], dx = d.x - c.x, dy = d.y - c.y, dist2 = dx * dx + dy * dy, min = RAD * 2;
          if (dist2 < min * min && dist2 > 1e-6) {
            var dist = Math.sqrt(dist2), push = (min - dist) / 2, nx = dx / dist, ny = dy / dist;
            c.x -= nx * push; c.y -= ny * push; d.x += nx * push; d.y += ny * push;
          }
        }
        if (c.x < L + RAD) { c.x = L + RAD; c.px = c.x + (c.x - c.px) * .3; }
        if (c.x > R - RAD) { c.x = R - RAD; c.px = c.x + (c.x - c.px) * .3; }
        if (c.y > FLOOR - RAD) { c.y = FLOOR - RAD; c.py = c.y + (c.y - c.py) * .25; c.px = c.x - (c.x - c.px) * .8; }
      }
    }
    for (i = 0; i < coins.length; i++) { c = coins[i]; moved += Math.abs(c.x - c.px) + Math.abs(c.y - c.py); }
    return moved;
  }

  function jarPath() {   /* the bag: a soft pouch with rounded shoulders */
    ctx.beginPath();
    ctx.moveTo(17, 11); ctx.lineTo(47, 11);
    ctx.quadraticCurveTo(57, 11, 57, 21); ctx.lineTo(57, 69);
    ctx.quadraticCurveTo(57, 77, 49, 77); ctx.lineTo(15, 77);
    ctx.quadraticCurveTo(7, 77, 7, 69); ctx.lineTo(7, 21);
    ctx.quadraticCurveTo(7, 11, 17, 11); ctx.closePath();
  }

  function draw() {
    ctx.setTransform(dpr * scale, 0, 0, dpr * scale, 0, 0);
    ctx.clearRect(0, 0, W, H);
    // bag film
    jarPath(); ctx.fillStyle = 'rgba(122, 10, 22, .08)'; ctx.fill();
    ctx.save(); jarPath(); ctx.clip();
    for (var i = 0; i < coins.length; i++) {
      var c = coins[i];
      ctx.beginPath(); ctx.arc(c.x, c.y, RAD, 0, Math.PI * 2);
      ctx.fillStyle = c.c; ctx.fill();
      ctx.lineWidth = .9; ctx.strokeStyle = TOKENS.black; ctx.stroke();
      ctx.beginPath(); ctx.arc(c.x, c.y, RAD * .5, 0, Math.PI * 2); ctx.lineWidth = .6; ctx.stroke();
    }
    ctx.restore();
    // outline, two ports and the hanger tab
    jarPath(); ctx.lineWidth = 1.6; ctx.strokeStyle = TOKENS.black; ctx.stroke();
    ctx.fillStyle = TOKENS.red; ctx.lineWidth = 1.2;
    ctx.fillRect(24, 3, 5, 8); ctx.strokeRect(24, 3, 5, 8);
    ctx.fillRect(35, 3, 5, 8); ctx.strokeRect(35, 3, 5, 8);
    ctx.fillStyle = TOKENS.white; ctx.fillRect(17, 15, 30, 9); ctx.strokeRect(17, 15, 30, 9);
    ctx.fillStyle = TOKENS.red; ctx.fillRect(20, 18, 3, 3); ctx.fillRect(25, 18, 19, 3);
    // glint
    ctx.beginPath(); ctx.moveTo(12, 28); ctx.lineTo(12, 50); ctx.lineWidth = 1.6; ctx.strokeStyle = TOKENS.white; ctx.stroke();
  }

  var lastSum = -1;
  function label() {
    var p = 0;
    for (var i = 0; i < coins.length; i++) p += coins[i].a;
    if (p === lastSum) return;
    lastSum = p;
    totalEl.textContent = (p / 1000).toFixed(2) + ' L';
    countEl.textContent = coins.length + (coins.length === 1 ? ' donor' : ' donors');
    btn.classList.add('bump'); clearTimeout(label.t); label.t = setTimeout(function () { btn.classList.remove('bump'); }, 260);
  }

  function loop(t) {
    var dt = Math.min(0.033, (t - last) / 1000 || 0.016); last = t;
    spawnT += dt;
    if (coins.length < target && spawnT > 0.07) { addCoin(); spawnT = 0; still = 0; }
    else if (coins.length > target && spawnT > 0.04) { coins.pop(); spawnT = 0; still = 0; }
    var moved = physics(dt);
    draw(); label();
    still = moved < 0.02 && coins.length === target ? still + 1 : 0;
    if (still > 40) { running = false; return; }
    requestAnimationFrame(loop);
  }
  function wake() { if (running) return; running = true; last = performance.now(); requestAnimationFrame(loop); }

  function settleNow() {
    while (coins.length < target) addCoin();
    while (coins.length > target) coins.pop();
    for (var i = 0; i < 260; i++) physics(0.016);
    draw(); label();
  }

  window.OLJar = {
    update: function (progress) {
      var t = Math.max(0, Math.min(MAX, Math.round(progress * MAX)));
      if (t === target) return;
      target = t;
      if (reduce) settleNow(); else wake();
    }
  };

  btn.addEventListener('click', function () {
    if (reduce) return;
    coins.forEach(function (c) { c.px = c.x + (Math.random() - .5) * 2.4; c.py = c.y + 1.8 + Math.random() * 1.6; });
    still = 0; wake();
  });

  window.addEventListener('resize', size);
  size();
})();
