/* SavePulse · page motion.
   Plain script; globals gsap, ScrollTrigger, CustomEase, Lenis, THREE. ?skip-intro skips the loader, ?static freezes motion. */
(function () {
  var q = location.search;
  var CALM = window.matchMedia('(prefers-reduced-motion: reduce)').matches || /[?&]static/.test(q);
  var SKIP = CALM || /[?&]skip-intro/.test(q) || !!window.ORBIT_LEDGER_SKIP_INTRO;   /* a host page can ask to skip the loader */
  /* Tunables: each Composer section's uichemy_controller_bridge publishes its values into window.ORBIT_LEDGER_MOTION.
     Outside WordPress nothing sets it and every default below is the original value. */
  var MO = window.ORBIT_LEDGER_MOTION || {};
  var M = function (k, d) { var v = MO[k]; return (v === undefined || v === null || v === '') ? d : v; };
  var MOBILE = window.matchMedia('(max-width: 767px)');
  var TOK = { black: '#140306', white: '#FFFFFF' };
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };

  if (SKIP) document.documentElement.classList.add('skip-intro');
  if (CALM) document.documentElement.classList.add('calm');

  /* images: retry once, never show alt text of a broken image */
  $$('img').forEach(function (img) {
    img.addEventListener('error', function () {
      if (!img.dataset.retry) { img.dataset.retry = '1'; var s = img.getAttribute('src'); img.src = s + (s.indexOf('?') < 0 ? '?r=1' : '&r=1'); }
      else img.classList.add('is-broken');
    });
  });

  if (!window.gsap || !window.ScrollTrigger) return;
  gsap.registerPlugin(ScrollTrigger, CustomEase);
  /* speed-test copy: the page reserves the hero pin's scroll space from first paint (html.ol-reserve); hand over to
     ScrollTrigger's real pin spacing inside its first refresh, so the card never visibly jumps. */
  ScrollTrigger.addEventListener('refreshInit', function () { document.documentElement.classList.remove('ol-reserve'); });
  /* digit roll ease (estimated spring-like settle for the counters) */
  CustomEase.create('olRoll', 'M0,0 C0.2,0.9 0.3,1.04 1,1');

  /* ---------- smooth scroll ---------- */
  var lenis = null;
  if (!CALM && window.Lenis) {
    lenis = new Lenis({ lerp: M('smooth_lerp', 0.1), smoothWheel: true });
    lenis.on('scroll', ScrollTrigger.update);
    gsap.ticker.add(function (t) { lenis.raf(t * 1000); });
    gsap.ticker.lagSmoothing(0);
    lenis.on('scroll', function (e) { if (window.OLJar) OLJar.update(e.progress || 0); });
  }
  function nativeProgress() {
    var max = document.documentElement.scrollHeight - window.innerHeight;
    if (window.OLJar) OLJar.update(max > 0 ? window.scrollY / max : 0);
  }
  if (!lenis) window.addEventListener('scroll', nativeProgress, { passive: true });

  $$('a[href^="#"]').forEach(function (a) {
    a.addEventListener('click', function (e) {
      var t = $(a.getAttribute('href')); if (!t) return;
      e.preventDefault();
      if (lenis) lenis.scrollTo(t, { duration: M('anchor_duration', 1.4) }); else t.scrollIntoView();
    });
  });

  /* ---------- loader + intro ----------
     Loader TL (defaults power3.inOut): times opacity 1 (delay .5); logo yPercent 25→0, opacity 0→1 0.9s;
     blur 10px→0 0.9s at +0.2; loader scale 1.2 + opacity 0 2.1s with logo opacity 0 0.7s at the same time.
     Intro TL: nav yPercent -100→0, opacity 0→1 2s power1.inOut at 0; hero head yPercent -20→0 and
     buttons yPercent 30→0, both 2.7s power3.out at 1.2. */
  (function clocks() {
    function fmt(tz) { try { return new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', timeZone: tz }).format(new Date()); } catch (e) { return '--:--'; } }
    $$('.loader__time').forEach(function (el) { el.querySelector('b').textContent = fmt(el.dataset.tz); });
    var fc = $('#footClock'); if (fc) fc.textContent = 'Delhi ' + fmt('Asia/Kolkata');
  })();

  var nav = $('#nav'), heroHead = $('#heroHead'), heroFoot = $('#heroFoot');
  function intro() {
    var tl7 = gsap.timeline({ paused: true });
    tl7.fromTo(nav, { yPercent: -100, opacity: 0 }, { yPercent: 0, opacity: 1, duration: 2, ease: 'power1.inOut' }, 0)
       .fromTo(heroHead.children, { yPercent: -20, opacity: 0 }, { yPercent: 0, opacity: 1, duration: M('intro_duration', 2.7), ease: M('intro_ease', 'power3.out') }, 1.2)
       .fromTo(heroFoot.children, { yPercent: 30, opacity: 0 }, { yPercent: 0, opacity: 1, duration: M('intro_duration', 2.7), ease: M('intro_ease', 'power3.out') }, 1.2)
       .fromTo('.hero__points', { opacity: 0 }, { opacity: 1, duration: 1.2, ease: 'power3.out' }, 1.6);
    return tl7;
  }
  if (SKIP) {
    var l = $('#loader'); if (l) l.remove();
  } else {
    if (lenis) lenis.stop();
    var tl7 = intro();
    var mark = $('.loader__mark');
    gsap.set(mark, { yPercent: 25, filter: 'blur(10px)', opacity: 0.01 });   /* 0.01, not 0: the browser can then measure the first screen at once */
    gsap.set([nav, '.hero__points'], { opacity: 0 }); gsap.set([heroHead.children, heroFoot.children], { opacity: 0 });
    var tl1 = gsap.timeline({ defaults: { ease: 'power3.inOut' } });
    tl1.to('.loader__time', { opacity: 1, delay: 0.5 })
       .to(mark, { yPercent: 0, opacity: 1, duration: 0.9 })
       .to(mark, { filter: 'blur(0px)', duration: 0.9 }, '<+=0.2')
       .to('#loader', { scale: 1.2, transformOrigin: 'center center', opacity: 0, duration: 2.1,
          onStart: function () { tl7.play(0); if (lenis) lenis.start(); },
          onComplete: function () { var el = $('#loader'); if (el) el.remove(); } })
       .to(mark, { opacity: 0, duration: 0.7 }, '<');
  }


  /* ---------- 1 · hero pin (measured) ----------
     pin 250vh, scrub 1. rotation.y -2.244→-0.628 rad (none, 0–0.5); header yPercent -120 (0–0.5);
     points autoAlpha 0, y 24, 0.25 each, stagger {amount .2, from random} at 0; scale 1.3→0.52 0.9 power2.out at 0.1;
     glow 1→0 0.15 power2.out at 0.2. Ours: header fades 0.35–0.5 so no sliver stays under the nav; tail 0.7–1.0 drops the card to y -1.69 and spins to -4.712 so the next
     section's measured start values line up. */
  var O = window.OLOrbit || { S: {}, onScrub: function () {} };
  var S = O.S, tick = function () { if (O.onScrub) O.onScrub(); };
  if (CALM) {
    /* still frame: a three-quarter pose, no scrub */
    S.rotY = -0.45; S.scale = 1; S.y = -0.48; S.edge = 1; S.glow = 1;
    if (O.render) O.render();
    /* card section still: front view of the card, copied from the WebGL canvas */
    var still = document.createElement('canvas'); still.className = 'card__still'; still.setAttribute('aria-hidden', 'true');
    $('#card').insertBefore(still, $('#cardHead'));
    var drawStill = function () { if (O.still) O.still({ rotY: 0, scale: 1, y: 0, edge: 1, glow: 0 }, still); };
    if ('IntersectionObserver' in window) new IntersectionObserver(function (en) { if (en[0].isIntersecting) requestAnimationFrame(drawStill); }).observe(still);
    else drawStill();
    window.addEventListener('resize', function () { requestAnimationFrame(drawStill); });
  } else {
  var heroTl = gsap.timeline({ scrollTrigger: { trigger: '#hero', start: 'top top', end: '+=' + M('hero_pin', 250) + '%', pin: true, scrub: M('card_scrub', 1), anticipatePin: 1 }, onUpdate: tick });
  heroTl.fromTo(S, { rotY: -2.244 }, { rotY: -0.628, ease: 'none', duration: 0.5 }, 0)
    .to(heroHead, { yPercent: -120, opacity: 1, ease: 'none', duration: 0.5 }, 0)
    .to(heroHead, { opacity: 0, ease: 'none', duration: 0.15 }, 0.35)
    .to('.point', { autoAlpha: 0, y: 24, duration: 0.25, ease: 'none', stagger: { amount: 0.2, from: 'random' } }, 0)
    .fromTo(S, { scale: 1.3 }, { scale: 0.52, duration: 0.9, ease: 'power2.out' }, 0.1)
    .fromTo(S, { glow: 1 }, { glow: 0, duration: 0.15, ease: 'power2.out' }, 0.2)
    .to(heroFoot, { opacity: 0, y: -40, duration: 0.3, ease: 'none' }, 0.2)
    .fromTo(S, { y: -0.48 }, { y: -1.69, duration: 0.3, ease: 'power2.inOut' }, 0.7)
    .to(S, { rotY: -4.712, duration: 0.3, ease: 'power2.inOut' }, 0.7);

  /* ---------- 2 · card (measured) ----------
     start top 10%, end bottom 90%, scrub 1. y -1.69→0.31 0.5 power3.out; rotation.y -4.712→0 0.7;
     value 0→1 0.2 none at 0.075 (edge glow); header opacity/yPercent/blur → 1/0/0 0.2 at 0.4. Ours: scale .52→0.9 with the rise. */
  var cardTl = gsap.timeline({ scrollTrigger: { trigger: '#card', start: 'top 10%', end: 'bottom 90%', scrub: M('card_scrub', 1) }, onUpdate: tick });
  cardTl.fromTo(S, { y: -1.69 }, { y: 0.31, duration: 0.5, ease: 'power3.out', immediateRender: false }, 0)
    .fromTo(S, { scale: 0.52 }, { scale: 0.9, duration: 0.5, ease: 'power3.out', immediateRender: false }, 0)
    .fromTo(S, { rotY: -4.712 }, { rotY: 0, duration: 0.7, ease: 'none', immediateRender: false }, 0)
    .fromTo(S, { edge: 0 }, { edge: 1, duration: 0.2, ease: 'none', immediateRender: false }, 0.075)
    .fromTo('#cardHead', { opacity: 0, yPercent: 30, filter: 'blur(8px)' }, { opacity: 1, yPercent: 0, filter: 'blur(0rem)', duration: 0.2, ease: 'power2.out' }, 0.4);
  gsap.to('#gl', { autoAlpha: 0, ease: 'none',
    scrollTrigger: { trigger: '#cardHead', start: 'top 88%', end: 'top 68%', scrub: M('card_scrub', 1) } });
  }

  /* ---------- spend list: li yPercent 110→0, blur 5px→0, opacity 0→1, 0.8s stagger 0.1 at top 80% ---------- */
  var rows = $$('.spend__row');
  if (!CALM) {
    gsap.set(rows, { yPercent: 110, opacity: 0, filter: 'blur(5px)' });
    ScrollTrigger.create({ trigger: '#spendList', start: 'top 80%', once: true,
      onEnter: function () { gsap.to(rows, { yPercent: 0, opacity: 1, filter: 'blur(0px)', duration: M('rows_duration', 0.8), stagger: M('rows_stagger', 0.1), ease: 'power3.out' }); } });
  }
  (function hoverFloat() {
    var fl = $('#spendFloat'), imgs = $$('img', fl);
    if (!fl || !window.matchMedia('(hover: hover)').matches) return;
    var xTo = gsap.quickTo(fl, 'x', { duration: 0.5, ease: 'power3.out' }), yTo = gsap.quickTo(fl, 'y', { duration: 0.5, ease: 'power3.out' });
    var lx = 0, ly = 0;
    window.addEventListener('pointermove', function (e) { lx = e.clientX; ly = e.clientY; }, { passive: true });
    rows.forEach(function (r) {
      r.addEventListener('mouseenter', function () {
        gsap.set(fl, { x: lx + 24, y: ly - 112 });
        imgs.forEach(function (im, i) { im.classList.toggle('on', i === +r.dataset.img); });
        gsap.to(fl, { autoAlpha: 1, scale: 1, rotation: -3, duration: 0.4, ease: 'power3.out' });
      });
      r.addEventListener('mouseleave', function () { gsap.to(fl, { autoAlpha: 0, scale: 0.9, rotation: 0, duration: 0.3, ease: 'power2.in' }); });
    });
    $('#spendList').addEventListener('mousemove', function (e) {
      xTo(e.clientX + 24); yTo(e.clientY - 112);
      var r = e.target.closest && e.target.closest('.spend__row');
      if (r && fl.style.visibility !== 'visible') r.dispatchEvent(new Event('mouseenter'));
    });
    var hideFloat = function () { if (fl.style.visibility === 'visible' || +fl.style.opacity > 0) gsap.to(fl, { autoAlpha: 0, duration: 0.2, overwrite: true }); };
    if (lenis) lenis.on('scroll', hideFloat); else window.addEventListener('scroll', hideFloat, { passive: true });
  })();

  /* ---------- 3 · app (estimated from frames) ----------
     reveal: y 40px→0, opacity 0→1, 1.0s power3.out at top 85%; window y 60px.
     panel parallax (scrub): back layer y 6vh→-6vh, front layer y 12vh→-12vh across the row's pass through the viewport. */
  if (!CALM) {
    $$('.reveal').forEach(function (el) {
      gsap.from(el, { y: 40, opacity: 0, duration: 1, ease: 'power3.out', scrollTrigger: { trigger: el, start: 'top 85%', once: true } });
    });
    gsap.from('#appWin', { y: 60, opacity: 0, duration: 1, ease: 'power3.out', scrollTrigger: { trigger: '#appWin', start: 'top 85%', once: true } });
    $$('.row').forEach(function (row) {
      var back = $('.pnl--back', row), front = $('.pnl--front', row);
      var st = { trigger: row, start: 'top bottom', end: 'bottom top', scrub: true };
      gsap.fromTo(back, { y: M('back_parallax', 6) + 'vh' }, { y: -M('back_parallax', 6) + 'vh', ease: 'none', scrollTrigger: st });
      gsap.fromTo(front, { y: M('front_parallax', 12) + 'vh' }, { y: -M('front_parallax', 12) + 'vh', ease: 'none', scrollTrigger: { trigger: row, start: 'top bottom', end: 'bottom top', scrub: true } });
    });
    gsap.to('.app__glow .g1', { xPercent: 18, yPercent: 10, duration: 9, ease: 'sine.inOut', yoyo: true, repeat: -1 });
    gsap.to('.app__glow .g2', { xPercent: -14, yPercent: 16, duration: 11, ease: 'sine.inOut', yoyo: true, repeat: -1 });
    gsap.to('.app__glow .g3', { xPercent: -10, yPercent: -12, duration: 10, ease: 'sine.inOut', yoyo: true, repeat: -1 });
  }

  /* ---------- 4 · features card field (estimated from frames) ----------
     pin 200vh, scrub 1. Each card z → z0 + 1500px, x/y spread ×(1 + 0.9p); fades in from depth (z < -1100)
     and out past z 500→800. Round-ups card: z -1400 → 0 (power2.out), settles centred. Title fades out and lifts
     -10vh over 0–0.4; closing line fades in over 0.8–1. Pointer parallax ±18px scaled by depth. */
  (function field() {
    var cards = $$('.fc'), title = $('#fTitle'), end = $('#fEnd');
    var mob = MOBILE.matches;
    if (mob) cards.forEach(function (c, i) { if (c.classList.contains('fc--pat') && i % 2) c.style.display = 'none'; });
    var data = cards.map(function (c, i) {
      return { el: c, x: +c.dataset.x * (mob ? 0.62 : 1), y: +c.dataset.y * (mob ? 0.9 : 1), z: +c.dataset.z, r: +c.dataset.r, hero: !!c.dataset.hero, ph: i * 1.7 };
    });
    var P = { p: 0 }, mx = 0, my = 0, smx = 0, smy = 0, t0 = performance.now();
    function clamp(v, a, b) { return v < a ? a : v > b ? b : v; }
    function render() {
      var p = P.p, t = (performance.now() - t0) / 1000;
      smx += (mx - smx) * 0.08; smy += (my - smy) * 0.08;
      var vw = window.innerWidth / 100, vh = window.innerHeight / 100;
      data.forEach(function (d) {
        var z, x, y, op, rz = d.r, ry = d.r * 0.6;
        var bob = CALM ? 0 : Math.sin(t * 0.8 + d.ph) * 6;
        if (d.hero) {
          var e = 1 - Math.pow(1 - p, 2);
          z = d.z + 1400 * e; x = 0; y = 0; op = clamp((z + 1600) / 600, 0, 1); rz = 0; ry = (1 - e) * -14;
        } else {
          z = d.z + p * 1500;
          var spread = 1 + p * M('field_spread', 0.9);
          x = d.x * vw * spread; y = d.y * vh * spread;
          op = clamp((z + 1600) / 600, 0, 1) * (1 - clamp((z - 500) / 300, 0, 1));
        }
        var depth = clamp((z + 1500) / 1500, 0, 1.5);
        x += smx * 18 * depth; y += smy * 18 * depth + bob;
        d.el.style.transform = 'translate3d(' + x.toFixed(1) + 'px,' + y.toFixed(1) + 'px,' + z.toFixed(1) + 'px) rotateZ(' + rz + 'deg) rotateY(' + ry.toFixed(2) + 'deg)';
        d.el.style.opacity = op.toFixed(3);
        d.el.style.visibility = op < 0.01 ? 'hidden' : 'visible';
      });
      title.style.opacity = (1 - clamp(p / 0.4, 0, 1)).toFixed(3);
      title.style.transform = 'translateY(' + (-10 * clamp(p / 0.4, 0, 1)).toFixed(2) + 'vh)';
      if (!CALM) end.style.opacity = clamp((p - 0.8) / 0.2, 0, 1).toFixed(3);
    }
    if (!CALM) gsap.to(P, { p: 1, ease: 'none', onUpdate: render,
      scrollTrigger: { trigger: '#features', start: 'top top', end: '+=' + M('field_pin', 200) + '%', pin: true, scrub: M('field_scrub', 1), anticipatePin: 1 } });
    if (!CALM && !mob) {
      window.addEventListener('pointermove', function (e) { mx = e.clientX / window.innerWidth - 0.5; my = e.clientY / window.innerHeight - 0.5; }, { passive: true });
    }
    var on = false;
    ScrollTrigger.create({ trigger: '#features', start: 'top bottom', end: '+=300%', onToggle: function (s) { on = s.isActive; } });
    if (!CALM) gsap.ticker.add(function () { if (on) render(); });
    render();
  })();

  /* ---------- 5 · numbers ---------- */
  function splitWords(el) {
    var words = el.textContent.trim().split(/\s+/);
    el.innerHTML = words.map(function (w) { return '<span class="w"><span class="wi">' + w + '</span></span>'; }).join(' ');
    el.setAttribute('aria-label', words.join(' '));
    return $$('.wi', el);
  }
  /* split words: yPercent 115→0, 1s power3.out, stagger 0.01, delay 0.5, trigger top bottom (measured) */
  $$('.split-words').forEach(function (el) {
    var w = splitWords(el);
    if (CALM) return;
    gsap.from(w, { yPercent: 115, duration: 1, ease: 'power3.out', stagger: 0.01, delay: 0.5, scrollTrigger: { trigger: el, start: 'top bottom', once: true } });
  });

  /* counters: one 0–9 strip per digit, rolled into place (0.9s, olRoll, 0.06 stagger per digit) at top 80% */
  $$('.roll').forEach(function (el) {
    var v = el.dataset.value, html = '';
    el.setAttribute('aria-label', v);
    for (var i = 0; i < v.length; i++) {
      var ch = v[i];
      if (/\d/.test(ch)) {
        var s = ''; for (var k = 0; k < 10; k++) s += '<span>' + k + '</span>';
        html += '<span class="roll__d" aria-hidden="true"><span class="roll__s" data-d="' + ch + '">' + s + '</span></span>';
      } else html += '<span class="roll__c" aria-hidden="true">' + ch + '</span>';
    }
    el.innerHTML = html;
    var strips = $$('.roll__s', el);
    if (CALM) { strips.forEach(function (s) { gsap.set(s, { yPercent: -10 * +s.dataset.d }); }); return; }
    ScrollTrigger.create({ trigger: el, start: 'top 80%', once: true, onEnter: function () {
      strips.forEach(function (s, j) { gsap.fromTo(s, { yPercent: 0 }, { yPercent: -10 * +s.dataset.d - (s.dataset.d === '0' ? 0 : 0), duration: 0.9, ease: 'olRoll', delay: j * 0.06 }); });
    } });
  });

  /* earning dot: scale 0.963↔1, opacity 0.80↔1, 1.2s sine.inOut yoyo; count ticks up by one every 1.4s */
  if (!CALM) {
    gsap.fromTo('.earning__dot', { scale: 0.963, opacity: 0.8 }, { scale: 1, opacity: 1, duration: 1.2, ease: 'sine.inOut', yoyo: true, repeat: -1 });
  }
  /* live donor count & hero activity pills from existing public APIs */
  (function liveStats() {
    var local = ['127.0.0.1', 'localhost'].indexOf(location.hostname) !== -1 && location.port !== '8000';
    var apiBase = local ? 'http://' + location.hostname + ':8000' : '';
    var creds = local ? 'include' : 'same-origin';
    var ev = $('#earnVal');

    function setPointText(selector, text) {
      var el = $('.hero__points ' + selector);
      if (!el) return;
      var icon = $('i', el);
      while (el.lastChild && el.lastChild !== icon) el.removeChild(el.lastChild);
      if (icon) el.appendChild(document.createTextNode(String(text)));
      else el.textContent = String(text);
    }

    fetch(apiBase + '/api/public?action=stats', { credentials: creds }).then(function (r) { return r.ok ? r.json() : null; }).then(function (s) {
      var hasDonors = s && typeof s.donors === 'number' && Number.isFinite(s.donors);
      if (ev) {
        ev.textContent = hasDonors ? s.donors.toLocaleString('en-IN') : '—';
        if (hasDonors && !CALM) gsap.fromTo(ev, { yPercent: 40, opacity: 0 }, { yPercent: 0, opacity: 1, duration: 0.4, ease: 'power3.out' });
      }
      if (hasDonors) setPointText('.p5', s.donors.toLocaleString('en-IN') + ' verified ' + (s.donors === 1 ? 'donor' : 'donors'));
    }).catch(function () { if (ev) ev.textContent = '—'; });

    fetch(apiBase + '/api/public?action=requests', { credentials: creds }).then(function (r) { return r.ok ? r.json() : null; }).then(function (d) {
      if (!d || !Array.isArray(d.requests)) return;
      var list = d.requests;
      var firstCity = list[0] && typeof list[0].city === 'string' ? list[0].city.trim() : '';
      if (list[0] && list[0].blood_group && firstCity) {
        setPointText('.p2', list[0].blood_group + ' needed · ' + firstCity);
      } else {
        setPointText('.p2', 'Open blood needs · 0');
      }
      var secondCity = list[1] && typeof list[1].city === 'string' ? list[1].city.trim() : '';
      if (list[1] && list[1].blood_group && secondCity) {
        var units = typeof list[1].units === 'number' && list[1].units > 0 ? list[1].units : 1;
        setPointText('.p1', '+' + units + (units === 1 ? ' unit ' : ' units ') + list[1].blood_group + ' · ' + secondCity);
      }
    }).catch(function () { /* keep static fallback labels on network failure */ });
  })();

  /* chart: lines clip inset(0 100% 0 44px) → inset(0 0% 0 44px) 1.6s power2.inOut at top 70%; pills fade in after */
  (function chart() {
    var N = 52, H = 400, top = 40, bottom = 399, max = 800;
    function Y(v) { return bottom - v / max * (bottom - top); }
    var jar = [], reg = [], orb = [];
    for (var w = 0; w <= N; w++) {
      jar.push(10 * w);
      reg.push(10 * w * (1 + 0.0006 * w));
      orb.push(10 * w + 4.19 * w + 14 * Math.sin(w / 5) * (w / N) + 0.06 * w * w + (w > 46 ? (w - 46) * 9 : 0));
    }
    var k = (742 - 520) / (orb[N] - 520); for (w = 0; w <= N; w++) orb[w] = 10 * w + (orb[w] - 10 * w) * k;
    function path(a) { return a.map(function (v, i) { return (i ? 'L' : 'M') + (i / N * 1000).toFixed(1) + ',' + Y(v).toFixed(1); }).join(''); }
    $('#p1').setAttribute('d', path(orb)); $('#p2').setAttribute('d', path(reg)); $('#p3').setAttribute('d', path(jar));
    $('#pArea').setAttribute('d', path(orb) + 'L1000,' + bottom + 'L0,' + bottom + 'Z');
    // grid + labels at 800 / 500 / 200 / 0 units
    var lines = $$('.chart__grid line'), labs = $$('.chart__y'), vals = [800, 500, 200, 0];
    vals.forEach(function (v, i) { var y = Y(v); lines[i].setAttribute('y1', y); lines[i].setAttribute('y2', y); labs[i].style.top = (y / H * 100) + '%'; });
    var ends = [orb[N], reg[N], jar[N]];
    ['#pill1', '#pill2', '#pill3'].forEach(function (id, i) {
      var y = Y(ends[i]) / H * 100; if (i === 1) y -= 4.5; if (i === 2) y += 4.5;
      $(id).style.top = y + '%';
    });
    if (CALM) { $('#chartLines').style.clipPath = 'inset(0px 0% 0px 44px)'; gsap.set('.chart__pill', { opacity: 1 }); return; }
    var tl = gsap.timeline({ scrollTrigger: { trigger: '#chart', start: 'top 70%', once: true } });
    tl.fromTo('#chartLines', { clipPath: 'inset(0px 100% 0px 44px)' }, { clipPath: 'inset(0px 0% 0px 44px)', duration: M('chart_duration', 1.6), ease: M('chart_ease', 'power2.inOut') })
      .fromTo('.chart__pill', { opacity: 0, x: -8 }, { opacity: 1, x: 0, duration: 0.4, stagger: 0.12, ease: 'power2.out' }, '-=0.2');
  })();

  /* ---------- 6 · safety: blocks opacity 0, y 1.5rem → 0, 0.8s power3.out, stagger 0.01, delay 0.5, trigger top bottom ---------- */
  if (!CALM) {
    $$('.fade-up').forEach(function (el) {
      gsap.from(el, { opacity: 0, y: '1.5rem', duration: M('fade_duration', 0.8), ease: 'power3.out', stagger: 0.01, delay: M('fade_delay', 0.5), scrollTrigger: { trigger: el, start: 'top bottom', once: true } });
    });
  }

  /* ---------- 7 · drop characters: idle bob y ±8px, rotation ±4°, 2.4–3.6s sine.inOut yoyo; hover hop y -18px 0.35s ---------- */
  $$('.ch').forEach(function (ch, i) {
    if (CALM) return;
    var r = function (a, b) { return a + Math.random() * (b - a); };
    gsap.fromTo(ch, { y: -8, rotation: -4 * (i % 2 ? 1 : -1) }, { y: 8, rotation: 4 * (i % 2 ? 1 : -1), duration: r(M('bob_min', 2.4), M('bob_max', 3.6)), ease: 'sine.inOut', yoyo: true, repeat: -1, delay: -r(0, 3) });
    ch.addEventListener('mouseenter', function () {
      gsap.fromTo(ch, { scale: 1 }, { scale: 1.08, yoyo: true, repeat: 1, duration: 0.35, ease: 'power2.out' });
      gsap.to(ch, { marginTop: -18, duration: 0.35, ease: 'power2.out', yoyo: true, repeat: 1 });
    });
  });
  if (!CALM) {
    gsap.from('.join__word', { yPercent: 40, opacity: 0, duration: M('word_duration', 1.2), ease: 'power3.out', scrollTrigger: { trigger: '.join__word', start: 'top bottom', once: true } });
  }

  /* ---------- nav ink + backing switch: start top 100px → end top top, scrub (created after the pins so starts are correct) ---------- */
  (function navInk() {
    var secs = $$('[data-ink]'), prev = null, prevBg = null;
    var col = function (k) { return k === 'light' ? TOK.white : TOK.black; };
    var BG = { red: '#7A0A16', white: '#FFFFFF', maroon: '#3A0711', blush: '#FFE4E6', rose: '#FF8A94' };
    secs.forEach(function (s, i) {
      var ink = s.dataset.ink, bg = BG[s.dataset.bg];
      if (i === 0) { nav.style.setProperty('--nav-ink', col(ink)); nav.style.setProperty('--nav-bg', bg); nav.dataset.ink = ink; prev = ink; prevBg = bg; return; }
      if (ink !== prev || bg !== prevBg) {
        var from = prev;
        var fromBg = prevBg;
        /* bg: hard switch at the midpoint of the ink scrub (top 50px) so no in-between tint is ever shown */
        ScrollTrigger.create({ trigger: s, start: 'top 50px',
          onEnter: function () { nav.style.setProperty('--nav-bg', bg); }, onLeaveBack: function () { nav.style.setProperty('--nav-bg', fromBg); } });
        if (ink !== from) gsap.fromTo(nav, { '--nav-ink': col(from) }, { '--nav-ink': col(ink), ease: 'none', immediateRender: false,
          scrollTrigger: { trigger: s, start: 'top 100px', end: 'top top', scrub: true,
            onLeave: function () { nav.dataset.ink = ink; }, onEnterBack: function () { nav.dataset.ink = from; } } });
      }
      prev = ink; prevBg = bg;
    });
  })();
  ScrollTrigger.sort();

  /* footer wordmark: fit to the content width */
  function fitWord() {
    var w = $('.join__word'); if (!w) return;
    w.style.fontSize = '100px'; w.style.display = 'inline-block'; w.style.width = 'auto';
    var mw = w.scrollWidth, avail = document.documentElement.clientWidth - 2 * parseFloat(getComputedStyle($('.join__links')).paddingLeft);
    w.style.display = ''; w.style.width = '';
    w.style.fontSize = Math.floor(100 * avail / mw * 0.99) + 'px';
  }
  fitWord(); window.addEventListener('resize', fitWord);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(fitWord);

  /* keep trigger positions honest whenever the document height changes (fonts, images, calm layout) */
  if ('ResizeObserver' in window) {
    /* speed-test copy: a refresh re-lays out the pinned sections, which itself changes the body height. Take the
       height left by each refresh as the new baseline, so ScrollTrigger cannot keep re-triggering itself, and cap
       automatic refreshes as a safety net. */
    var lastH = document.body.offsetHeight, rt = 0, autoRefreshes = 0;
    ScrollTrigger.addEventListener('refresh', function () { lastH = document.body.offsetHeight; });
    new ResizeObserver(function () {
      if (ScrollTrigger.isRefreshing) return;
      var h = document.body.offsetHeight; if (Math.abs(h - lastH) < 2) return; lastH = h;
      if (autoRefreshes >= 12) return;
      clearTimeout(rt); rt = setTimeout(function () { autoRefreshes++; ScrollTrigger.refresh(); }, 200);
    }).observe(document.body);
  }

  /* refresh once fonts + images settle */
  window.addEventListener('load', function () { ScrollTrigger.refresh(); nativeProgress(); });
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { ScrollTrigger.refresh(); });
  /* speed-test copy: every pin now exists, so drop the reserved hero space and re-measure in this same task -
     no frame is painted in between, so nothing visibly moves. */
  if (document.documentElement.classList.contains('ol-reserve')) { document.documentElement.classList.remove('ol-reserve'); ScrollTrigger.refresh(); }
  nativeProgress();
})();
