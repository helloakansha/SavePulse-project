(function () {
  // LPS model loader: turns window.LPS_MODELS[name] (written by lpsexport.py from Blender) into a THREE.Group.
  // Classic script, needs the global THREE (r158 UMD). Works on file:// because models load as classic script tags.
  // API:
  //   LPSModel.build(name, {override:{matName:{color:'#hex',...}}, material:'standard'|'physical', flat:false})
  //      -> THREE.Group (or null if the model script hasn't loaded). group.userData.parts[partName] = Group with its pivot.
  //   LPSModel.fit(group, size)      -> scales/centres the group so its largest side = size, base at y=0. Returns scale.
  //   LPSModel.env(renderer, {top:'#hex', bottom:'#hex', key:'#hex'}) -> PMREM env texture from a soft gradient room
  //   LPSModel.ready(name, cb)       -> cb(model data) once window.LPS_MODELS[name] exists (polls up to 10 s).          

  function dec(b64, Type) {
    var bin = atob(b64), n = bin.length, buf = new ArrayBuffer(n), u8 = new Uint8Array(buf);
    for (var i = 0; i < n; i++) u8[i] = bin.charCodeAt(i);
    return new Type(buf);
  }
  function makeMat(m, kind, ov) {
    var o = Object.assign({}, m, ov || {});
    var P = { color: new THREE.Color(o.color), roughness: o.roughness, metalness: o.metalness,
      emissive: new THREE.Color(o.emissive || '#000000'), emissiveIntensity: o.emissiveIntensity || 0,
      transparent: o.opacity < 1, opacity: o.opacity, side: o.doubleSide ? THREE.DoubleSide : THREE.FrontSide };
    if (kind === 'physical' || o.transmission > 0) {
      P.transmission = o.transmission || 0; P.thickness = o.thickness || 0.5; P.ior = o.ior || 1.45;
      P.clearcoat = o.clearcoat || 0; P.clearcoatRoughness = o.clearcoatRoughness || 0.2;
      return new THREE.MeshPhysicalMaterial(P);
    }
    return new THREE.MeshStandardMaterial(P);
  }
  var LPSModel = {
    build: function (name, opts) {
      opts = opts || {};
      var d = (window.LPS_MODELS || {})[name]; if (!d) return null;
      var root = new THREE.Group(); root.name = name; root.userData.parts = {}; root.userData.materials = {};
      d.meshes.forEach(function (m) {
        var g = new THREE.BufferGeometry();
        g.setAttribute('position', new THREE.BufferAttribute(dec(m.pos, Float32Array), 3));
        if (m.nrm8) g.setAttribute('normal', new THREE.BufferAttribute(dec(m.nrm8, Int8Array), 3, true));
        else g.setAttribute('normal', new THREE.BufferAttribute(dec(m.nrm, Float32Array), 3));
        if (m.uv) g.setAttribute('uv', new THREE.BufferAttribute(dec(m.uv, Float32Array), 2));
        g.setIndex(new THREE.BufferAttribute(dec(m.idx, m.idx32 ? Uint32Array : Uint16Array), 1));
        if (opts.flat) { g = g.toNonIndexed(); g.computeVertexNormals(); }
        g.computeBoundingSphere();
        var key = m.mat.name, mat = root.userData.materials[key];
        if (!mat) { mat = makeMat(m.mat, opts.material, (opts.override || {})[key]); root.userData.materials[key] = mat; }
        var mesh = new THREE.Mesh(g, mat); mesh.name = m.name;
        if (m.part) {
          var p = root.userData.parts[m.part];
          if (!p) { p = new THREE.Group(); p.name = m.part; p.position.fromArray(m.pivot); root.add(p); root.userData.parts[m.part] = p; }
          mesh.position.set(-m.pivot[0], -m.pivot[1], -m.pivot[2]); p.add(mesh);
        } else root.add(mesh);
      });
      return root;
    },
    fit: function (group, size) {
      var box = new THREE.Box3().setFromObject(group), s = new THREE.Vector3(), c = new THREE.Vector3();
      box.getSize(s); box.getCenter(c);
      var k = size / Math.max(s.x, s.y, s.z || 1e-6);
      group.scale.multiplyScalar(k);
      group.position.set(-c.x * k, -box.min.y * k, -c.z * k);
      return k;
    },
    env: function (renderer, c) {
      c = c || {};
      var pm = new THREE.PMREMGenerator(renderer), sc = new THREE.Scene();
      var geo = new THREE.SphereGeometry(10, 32, 16), cols = [];
      var top = new THREE.Color(c.top || '#ffffff'), bot = new THREE.Color(c.bottom || '#666666');
      var pos = geo.attributes.position;
      for (var i = 0; i < pos.count; i++) { var t = (pos.getY(i) / 10 + 1) / 2, col = bot.clone().lerp(top, t); cols.push(col.r, col.g, col.b); }
      geo.setAttribute('color', new THREE.Float32BufferAttribute(cols, 3));
      sc.add(new THREE.Mesh(geo, new THREE.MeshBasicMaterial({ vertexColors: true, side: THREE.BackSide })));
      var key = new THREE.Mesh(new THREE.PlaneGeometry(6, 3), new THREE.MeshBasicMaterial({ color: new THREE.Color(c.key || '#ffffff').multiplyScalar(c.keyStrength || 4), side: THREE.DoubleSide }));
      key.position.set(4, 6, 3); key.lookAt(0, 0, 0); sc.add(key);
      var tex = pm.fromScene(sc, 0.04).texture; pm.dispose(); return tex;
    },
    ready: function (name, cb) {
      var t0 = Date.now();
      (function poll() {
        var d = (window.LPS_MODELS || {})[name];
        if (d) return cb(d);
        if (Date.now() - t0 < 10000) setTimeout(poll, 50); else cb(null);
      })();
    }
  };
  window.LPSModel = LPSModel;
})();
