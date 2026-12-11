/* TankTrouble melee adapter (in-page).
 *
 * Reads ground truth straight out of the running Phaser game (no pixels, no
 * network sniffing) and turns abstract actions into real input primitives.
 *
 *   window.__tt.snapshot()            -> full observation (see harness.py)
 *   window.__tt.inputs(channel, act)  -> {keys:{}, tap:[], cursor:[x,y]|null, click:bool}
 *   window.__tt.worldToPage(x, y)     -> page pixel for a world coordinate
 *   window.__tt.channelPlayerIds      -> {mouse: "22990530", arrows: ..., qwasd: ...}
 *
 * The harness applies the returned primitives with real (trusted) browser
 * events, so nothing here has to fake DOM events.
 */
(function () {
  // Re-pasting a newer build must replace the old one, not silently no-op.
  if (window.__tt) {
    try { window.__tt.stopTracking && window.__tt.stopTracking(); } catch (e) {}
    try { window.__tt.overlay && window.__tt.overlay(false); } catch (e) {}
    window.__tt = null;
  }

  var TAU = Math.PI * 2;
  function norm(a) {
    a = (a + Math.PI) % TAU;
    if (a < 0) a += TAU;
    return a - Math.PI;
  }

  var TT = {
    channelPlayerIds: {},
    channels: {
      mouse:  { type: 'mouse', canReverse: true },
      arrows: { type: 'keys', canReverse: true, left: 'ArrowLeft', right: 'ArrowRight', up: 'ArrowUp', down: 'ArrowDown', fire: 'Space' },
      qwasd:  { type: 'keys', canReverse: true, left: 'a', right: 'd', up: 'w', down: 's', fire: 'q' }
    },
    normAngle: norm,
    lastSnap: null,
    view: null
  };
  window.__tt = TT;

  /* ---------- locate the Phaser game ---------- */
  // Several Phaser instances run at once (HUD plate bar, icon bar, the actual
  // arena). Their canvas size changes with the window, so we cannot key off a
  // fixed 1360x1020. Identify the world instance by the live state it exposes.
  function isWorldGame(g) {
    if (!g || !g.state) return false;
    try {
      var st = g.state.getCurrentState();
      return !!(st && st.tankGroup && st.gameController);
    } catch (e) { return false; }
  }
  TT.game = function () {
    if (isWorldGame(window.__game)) return window.__game;
    var inst = (window.PIXI && window.PIXI.instances) || [];
    var fallback = null;
    for (var i = 0; i < inst.length; i++) {
      var r = inst[i];
      if (!r || !r.game || !r.game.state || !r.game.canvas) continue;
      if (isWorldGame(r.game)) { window.__game = r.game; return r.game; }
      fallback = fallback || r.game;
    }
    if (fallback) window.__game = fallback;
    return fallback;
  };

  TT.worldToPage = function (wx, wy) {
    var v = TT.view;
    if (!v) return [0, 0];
    return [v.x0 + v.sx * wx, v.y0 + v.sy * wy];
  };

  /* ---------- projectile bookkeeping (velocity + owner) ----------
   *
   * "Packet capture": a timer samples every shell (and tank) several times per
   * frame, far faster than the policy loop could ever ask for. One snapshot per
   * tick then reports a least-squares velocity fitted over the samples since
   * the shell's last bounce, which is what makes trajectory prediction usable.
   */
  var prevProj = {};
  var projHist = {};
  var tankHist = {};
  // Capture at 4ms (was 8ms): when a shell genuinely cannot be avoided the
  // extra samples give a sharper velocity fit for the last-ditch dodge.
  // HIST_MAX keeps the same ~192ms window (48*4ms) as before (24*8ms).
  var TRACK_MS = 4, HIST_MAX = 48, BOUNCE_ANGLE = 0.3;

  function pushSample(hist, t, x, y, dir) {
    // a kink in the path means a bounce: everything older belongs to another leg
    if (hist.length && dir !== null) {
      var last = hist[hist.length - 1];
      var dx = x - last.x, dy = y - last.y;
      var sp = Math.hypot(dx, dy);
      if (sp > 0.5) {
        var a = Math.atan2(dy, dx);
        if (Math.abs(norm(a - dir)) > BOUNCE_ANGLE) {
          hist.bounces = (hist.bounces || 0) + 1;
          hist.length = 0;
        }
      }
    }
    hist.push({ t: t, x: x, y: y });
    if (hist.length > HIST_MAX) hist.shift();
  }

  function fitVelocity(hist) {
    var n = hist.length;
    if (n < 2) return null;
    var t0 = hist[0].t, mt = 0, mx = 0, my = 0, i;
    for (i = 0; i < n; i++) {
      mt += hist[i].t - t0; mx += hist[i].x; my += hist[i].y;
    }
    mt /= n; mx /= n; my /= n;
    var den = 0, sx = 0, sy = 0;
    for (i = 0; i < n; i++) {
      var dt = hist[i].t - t0 - mt;
      den += dt * dt;
      sx += dt * (hist[i].x - mx);
      sy += dt * (hist[i].y - my);
    }
    if (den < 1e-9) return null;
    return { vx: sx / den, vy: sy / den, n: n };
  }

  // Shells only ever travel at one speed and only change direction by
  // bouncing, so the direction is what matters. Take the newest few steps,
  // throw away any that disagree with the newest one (that is a bounce still
  // inside the window) and average what is left. Sampling faster than the game
  // updates gives duplicate positions, which are skipped.
  var SHELL_SPEED = 375;
  function shellVelocity(hist) {
    var pts = [], i;
    for (i = 0; i < hist.length; i++) {
      var h = hist[i];
      if (!pts.length || pts[pts.length - 1].x !== h.x || pts[pts.length - 1].y !== h.y) {
        pts.push(h);
      }
    }
    if (pts.length < 2) return null;
    var dirs = [];
    for (i = pts.length - 1; i > 0 && dirs.length < 5; i--) {
      var dx = pts[i].x - pts[i - 1].x, dy = pts[i].y - pts[i - 1].y;
      var dt = (pts[i].t - pts[i - 1].t) / 1000;
      if (dt <= 0 || Math.hypot(dx, dy) < 0.5) continue;
      dirs.push(Math.atan2(dy, dx));
    }
    if (!dirs.length) return null;
    var ref = dirs[0], sx = 0, sy = 0, kept = 0;
    for (i = 0; i < dirs.length; i++) {
      if (Math.abs(norm(dirs[i] - ref)) < 0.3) {
        sx += Math.cos(dirs[i]); sy += Math.sin(dirs[i]); kept++;
      }
    }
    var ang = Math.atan2(sy, sx);
    var fit = fitVelocity(hist);
    var sp = fit ? Math.hypot(fit.vx, fit.vy) : 0;
    if (sp < 300 || sp > 450) sp = SHELL_SPEED;
    return { vx: Math.cos(ang) * sp, vy: Math.sin(ang) * sp, n: kept };
  }

  TT.track = function () {
    var g = TT.game();
    if (!g) return;
    var s = g.state.getCurrentState();
    if (!s || !s.projectileGroup || !s.tankGroup) return;
    var now = performance.now(), seen = {}, i;
    for (i = 0; i < s.projectileGroup.children.length; i++) {
      var p = s.projectileGroup.children[i];
      if (!p.alive) continue;
      var pid = String(p.projectileId);
      seen[pid] = true;
      var h = projHist[pid];
      if (!h) h = projHist[pid] = [];
      var v = fitVelocity(h);
      pushSample(h, now, p.x, p.y, v && Math.hypot(v.vx, v.vy) > 1
                ? Math.atan2(v.vy, v.vx) : null);
    }
    for (var k in projHist) if (!seen[k]) delete projHist[k];

    var tseen = {};
    for (i = 0; i < s.tankGroup.children.length; i++) {
      var t = s.tankGroup.children[i];
      if (!t.playerId) continue;
      var tid = String(t.playerId);
      tseen[tid] = true;
      var th = tankHist[tid];
      if (!th) th = tankHist[tid] = [];
      var tv = fitVelocity(th);
      pushSample(th, now, t.x, t.y, tv && Math.hypot(tv.vx, tv.vy) > 1
                ? Math.atan2(tv.vy, tv.vx) : null);
    }
    for (var tk in tankHist) if (!tseen[tk]) delete tankHist[tk];
  };

  TT.startTracking = function () {
    if (TT.trackTimer) return;
    TT.trackTimer = setInterval(TT.track, TRACK_MS);
  };
  TT.stopTracking = function () {
    if (TT.trackTimer) { clearInterval(TT.trackTimer); TT.trackTimer = null; }
  };
  TT.trackInfo = function () {
    return { ms: TRACK_MS, shells: Object.keys(projHist).length,
             tanks: Object.keys(tankHist).length };
  };

  TT.attribute = function (p, rec, tanks) {
    var sp = Math.hypot(rec.vx, rec.vy);
    var best = null, bestScore = 1e9;
    for (var i = 0; i < tanks.length; i++) {
      var t = tanks[i];
      if (!t.alive) continue;
      var d = Math.hypot(p.x - t.x, p.y - t.y);
      if (d > 170) continue;
      var score = d;
      if (sp > 1) score = d + Math.abs(norm(Math.atan2(rec.vy, rec.vx) - t.rot)) * 120;
      if (score < bestScore) { bestScore = score; best = t; }
    }
    return best ? best.id : null;
  };

  /* ---------- observation ---------- */
  TT.snapshot = function () {
    var g = TT.game();
    if (!g) return null;
    var s = g.state.getCurrentState();
    if (!s || !s.tankGroup || !s.projectileGroup || !s.mazeWallGroup || !s.gameController) return null;
    var gc = s.gameController, now = performance.now();

    var rect = g.canvas.getBoundingClientRect();
    var kx = rect.width / g.canvas.width, ky = rect.height / g.canvas.height;
    var gg = s.gameGroup;
    TT.view = {
      x0: rect.left + gg.x * kx, y0: rect.top + gg.y * ky,
      sx: gg.scale.x * kx, sy: gg.scale.y * ky
    };

    var tanks = [];
    for (var i = 0; i < s.tankGroup.children.length; i++) {
      var t = s.tankGroup.children[i];
      if (!t.playerId) continue;
      var tv = fitVelocity(tankHist[String(t.playerId)] || []);
      tanks.push({
        // The sprite's rotation is 90 degrees off the tank's real facing: it
        // drives, aims and shoots along rot - PI/2 (measured from recorded
        // games). Policies work in facing space, so report that instead.
        id: String(t.playerId), x: t.x, y: t.y,
        rot: t.rotation - Math.PI / 2, rawRot: t.rotation,
        // fitVelocity works in units per millisecond (performance.now), the
        // rest of the stack (and enemie leading) wants units per second.
        vx: tv ? tv.vx * 1000 : 0, vy: tv ? tv.vy * 1000 : 0,
        alive: !!t.alive, hp: t.health | 0
      });
    }

    var projectiles = [], seen = {};
    for (var j = 0; j < s.projectileGroup.children.length; j++) {
      var p = s.projectileGroup.children[j];
      if (!p.alive) continue;
      var id = String(p.projectileId);
      seen[id] = true;
      var rec = prevProj[id];
      if (!rec) {
        rec = prevProj[id] = { x: p.x, y: p.y, t: now, born: now, n: 0, vx: 0, vy: 0, owner: null };
      }
      var dt = (now - rec.t) / 1000;
      if (dt > 1e-3) {
        rec.vx = (p.x - rec.x) / dt;
        rec.vy = (p.y - rec.y) / dt;
        rec.x = p.x; rec.y = p.y; rec.t = now; rec.n++;
      }
      // prefer the high-rate fit; fall back to the tick-to-tick difference
      var hist = projHist[id] || [];
      var fit = shellVelocity(hist);
      var vx = fit ? fit.vx : rec.vx;
      var vy = fit ? fit.vy : rec.vy;
      if (rec.n === 1 && !rec.owner) {
        rec.owner = TT.attribute(p, { vx: vx, vy: vy }, tanks);
      }
      projectiles.push({
        id: id, x: p.x, y: p.y, vx: vx, vy: vy,
        samples: fit ? fit.n : 1, bounces: hist.bounces || 0,
        owner: rec.owner, age: (now - rec.born) / 1000, type: p.type | 0
      });
    }
    for (var pid in prevProj) if (!seen[pid]) delete prevProj[pid];

    var walls = [];
    for (var w = 0; w < s.mazeWallGroup.children.length; w++) {
      var ws = s.mazeWallGroup.children[w];
      if (!ws.visible) continue;
      var fr = (ws.texture && ws.texture.frame) || ws._frame;
      var fw = fr ? fr.width : 224, fh = fr ? fr.height : 24;
      var horiz = Math.abs(Math.sin(ws.rotation)) < 0.5;
      var hx = (horiz ? fw : fh) / 2, hy = (horiz ? fh : fw) / 2;
      walls.push([ws.x - hx, ws.y - hy, ws.x + hx, ws.y + hy]);
    }
    var map = { x0: 1e9, y0: 1e9, x1: -1e9, y1: -1e9 };
    var minCx = 1e9, minCy = 1e9, maxCx = -1e9, maxCy = -1e9;
    for (var m = 0; m < walls.length; m++) {
      map.x0 = Math.min(map.x0, walls[m][0]); map.y0 = Math.min(map.y0, walls[m][1]);
      map.x1 = Math.max(map.x1, walls[m][2]); map.y1 = Math.max(map.y1, walls[m][3]);
      var cx = (walls[m][0] + walls[m][2]) / 2, cy = (walls[m][1] + walls[m][3]) / 2;
      minCx = Math.min(minCx, cx); minCy = Math.min(minCy, cy);
      maxCx = Math.max(maxCx, cx); maxCy = Math.max(maxCy, cy);
    }

    // The maze model knows which tiles exist at all (the arena is not a full
    // rectangle), which the wall sprites alone cannot tell us.
    var maze = null;
    var mz = gc.roundController && gc.roundController.model && gc.roundController.model.maze;
    if (mz && mz.data && mz.data.tiles && mz.width && mz.height) {
      var present = [];
      for (var tx = 0; tx < mz.data.tiles.length; tx++) {
        var col = [];
        for (var ty = 0; ty < mz.data.tiles[tx].length; ty++) {
          var tile = mz.data.tiles[tx][ty];
          col.push(!!(tile && tile[0]));
        }
        present.push(col);
      }
      var tileX = maxCx / mz.width, tileY = maxCy / mz.height;
      var tile = (tileX > 0 && Math.abs(tileX - tileY) < 1) ? Math.round((tileX + tileY) / 2) : 200;
      maze = {
        width: mz.width, height: mz.height, tile: tile,
        x0: Math.round(minCx), y0: Math.round(minCy), present: present
      };
    }

    var scores = {};
    var sc = (gc.model && gc.model.scores) || {};
    for (var k in sc) {
      var e = sc[k], spid = String(e.playerId);
      scores[spid] = scores[spid] || { kills: 0, deaths: 0 };
      if (e.type === 0) scores[spid].kills = e.value;
      else if (e.type === 1) scores[spid].deaths = e.value;
    }

    // supply crates (weapon pickups). Their position is exposed either as a
    // regular sprite x/y or as smoothedX/smoothedY depending on the build.
    var crates = [];
    if (s.crateGroup) {
      for (var ci = 0; ci < s.crateGroup.children.length; ci++) {
        var cc = s.crateGroup.children[ci];
        if (!cc.alive) continue;
        var cx = cc.x !== undefined ? cc.x : cc.smoothedX;
        var cy = cc.y !== undefined ? cc.y : cc.smoothedY;
        if (cx === undefined || cy === undefined) continue;
        crates.push({ id: String(cc.crateId), x: cx, y: cy, content: cc.contentFrame | 0 });
      }
    }

    TT.lastSnap = {
      t: now / 1000,
      round: gc.roundController ? gc.roundController.id : null,
      state: gc.model ? gc.model.state : null,
      countdown: gc.countDownValue | 0,
      map: map, view: TT.view, maze: maze,
      tanks: tanks, projectiles: projectiles, walls: walls, scores: scores,
      crates: crates
    };
    return TT.lastSnap;
  };

  /* ---------- mouse control law (copied from the game) ----------
   * The mouse tank is NOT "turn towards the cursor". The game converts the
   * cursor into the tank's local frame, takes (distance g, angle f from the
   * tank's nose, f > 0 = clockwise/right) and derives the four key states with
   * the branch below. To get a specific key state we therefore place the
   * cursor at a (g, f) that the branch maps onto it.
   */
  var M_D = 0.1, M_PD = 100, M_MRD = 200, M_PDA = 0.78;
  TT.mouseSim = function (g, f) {
    var close = g < M_MRD, I = false, fw = false, bk = false, lf = false, rt = false;
    if (f > Math.PI / 2 + M_D || f < -Math.PI / 2 - M_D) {
      if (f > 0 && close) { rt = true; I = true; } else lf = true;
    } else if (f > -Math.PI / 2 + M_D && f < Math.PI / 2 - M_D) {
      if (f > 0 && close) { lf = true; I = true; } else rt = true;
    } else if (f > 0) {
      if (close) I = true; else if (f > Math.PI / 2) lf = true; else rt = true;
    }
    if (g > M_PD) {
      if (close) { fw = !I; bk = I; }
      else if (f > -Math.PI / 2 - M_PDA && f < -Math.PI / 2 + M_PDA) fw = true;
    }
    return { forward: fw, back: bk, left: lf, right: rt };
  };

  // one verified cursor placement per key combination, [distance, local angle]
  var MOUSE_PLACE = {
    idle:       [60,  -Math.PI / 2],
    fwd:        [150, -Math.PI / 2],
    back:       [150,  Math.PI / 2],
    left:       [60,  -2.5],
    right:      [60,   2.5],
    fwd_left:   [300, -2.0],
    fwd_right:  [300, -1.1],
    back_left:  [150,  1.0],
    back_right: [150,  2.5]
  };

  TT.mouseKeyName = function (keys) {
    if (keys.forward && keys.left) return 'fwd_left';
    if (keys.forward && keys.right) return 'fwd_right';
    if (keys.back && keys.left) return 'back_left';
    if (keys.back && keys.right) return 'back_right';
    if (keys.forward) return 'fwd';
    if (keys.back) return 'back';
    if (keys.left) return 'left';
    if (keys.right) return 'right';
    return 'idle';
  };

  /* ---------- action -> input primitives ---------- */
  TT.inputs = function (channel, action) {
    var ch = TT.channels[channel];
    var out = { keys: {}, tap: [], cursor: null, click: false };
    var snap = TT.lastSnap;
    var pid = TT.channelPlayerIds[channel];
    var me = null;
    if (snap && pid) {
      for (var i = 0; i < snap.tanks.length; i++) if (snap.tanks[i].id === pid) me = snap.tanks[i];
    }
    if (!ch || !me || !me.alive || !action) return out;

    var heading = (typeof action.heading === 'number' && isFinite(action.heading)) ? action.heading : me.rot;
    var throttle = action.throttle > 0 ? 1 : (action.throttle < 0 ? -1 : 0);
    // heading is the direction we want the barrel to point; the sprite has to
    // be rotated a further +90 degrees for that to be true (see TT.snapshot)
    var err = norm(heading + Math.PI / 2 - (me.rawRot === undefined ? me.rot : me.rawRot));
    var want = {
      forward: throttle > 0, back: throttle < 0,
      left: err < -0.05, right: err > 0.05
    };

    if (ch.type === 'mouse') {
      var place = MOUSE_PLACE[TT.mouseKeyName(want)];
      var g = TT.game(), s = g.state.getCurrentState(), gg = s.gameGroup;
      var ang = (me.rawRot === undefined ? me.rot : me.rawRot) + place[1];
      var wx = me.x + Math.cos(ang) * place[0], wy = me.y + Math.sin(ang) * place[0];
      // world -> game canvas -> page, the same way the game reads the pointer
      var cx = gg.x + wx * gg.scale.x, cy = gg.y + wy * gg.scale.y;
      var b = g.scale.bounds, l = g.scale.scaleFactor;
      out.cursor = [cx / l.x + b.x, cy / l.y + b.y];
      out.click = !!action.fire;
    } else {
      if (want.left) out.keys[ch.left] = true;
      else if (want.right) out.keys[ch.right] = true;
      if (want.forward) out.keys[ch.up] = true;
      else if (want.back) out.keys[ch.down] = true;
      if (action.fire) out.tap.push(ch.fire);
    }
    return out;
  };

  /* ---------- debug overlay ----------
   * Draws what the policy currently believes: every tracked shell's predicted
   * trajectory, the threat radius around us, the heading we just commanded and
   * the shell we are about to fire. Turn it on to watch the bot think:
   *   __tt.overlay(true)
   */
  TT.overlay = function (on) {
    if (!on) {
      if (TT.ovTimer) { clearInterval(TT.ovTimer); TT.ovTimer = null; }
      if (TT.ovCanvas) { TT.ovCanvas.remove(); TT.ovCanvas = null; }
      return;
    }
    if (TT.ovCanvas) return;
    var c = document.createElement('canvas');
    c.style.cssText = 'position:fixed;left:0;top:0;pointer-events:none;z-index:99999';
    document.body.appendChild(c);
    TT.ovCanvas = c;
    TT.ovTimer = setInterval(TT.drawOverlay, 33);
  };

  TT.setDebug = function (d) { TT.debug = d; };

  TT.drawOverlay = function () {
    var c = TT.ovCanvas, snap = TT.lastSnap, d = TT.debug;
    if (!c || !snap || !TT.view) return;
    var g = TT.game();
    var rect = g.canvas.getBoundingClientRect();
    c.width = rect.width; c.height = rect.height;
    c.style.left = rect.left + 'px'; c.style.top = rect.top + 'px';
    var ctx = c.getContext('2d');
    ctx.clearRect(0, 0, c.width, c.height);
    var v = TT.view;
    function px(x, y) { return [v.x0 - rect.left + v.sx * x, v.y0 - rect.top + v.sy * y]; }

    var me = d && d.me ? d.me : null;

    // predicted shell trajectories
    ctx.lineWidth = 2;
    if (d && d.paths) {
      for (var p = 0; p < d.paths.length; p++) {
        ctx.strokeStyle = d.paths[p].threat ? 'rgba(255,60,60,0.9)'
                        : (d.paths[p].warn ? 'rgba(255,150,0,0.9)' : 'rgba(255,200,0,0.45)');
        ctx.beginPath();
        var pts = d.paths[p].pts;
        for (var k = 0; k < pts.length; k++) {
          var q = px(pts[k][0], pts[k][1]);
          if (k === 0) ctx.moveTo(q[0], q[1]); else ctx.lineTo(q[0], q[1]);
        }
        ctx.stroke();
      }
    }
    if (me) {
      var m = px(me.x, me.y);
      ctx.strokeStyle = 'rgba(255,255,255,0.7)';
      ctx.beginPath(); ctx.arc(m[0], m[1], 50 * v.sx, 0, 6.2832); ctx.stroke();
      if (d && typeof d.heading === 'number') {
        ctx.strokeStyle = d.fire ? 'rgba(0,255,120,0.95)' : 'rgba(80,180,255,0.9)';
        ctx.beginPath(); ctx.moveTo(m[0], m[1]);
        ctx.lineTo(m[0] + Math.cos(d.heading) * 90 * v.sx, m[1] + Math.sin(d.heading) * 90 * v.sy);
        ctx.stroke();
      }
    }
    ctx.fillStyle = 'rgba(0,0,0,0.6)';
    ctx.fillRect(4, 4, 330, 58);
    ctx.fillStyle = '#fff';
    ctx.font = '13px monospace';
    var lines = d ? [
      'mode ' + (d.mode || '?') + '  thr ' + d.throttle + '  fire ' + (d.fire ? 'YES' : 'no'),
      'threats ' + (d.nthreat || 0) + '  warn ' + (d.nwarn || 0) +
        '  shells ' + snap.projectiles.length +
        '  shot ' + (d.shot === null || d.shot === undefined ? '-' : d.shot.toFixed(2)),
      'tick ' + (d.tick || 0)
    ] : ['no debug info'];
    for (var L = 0; L < lines.length; L++) ctx.fillText(lines[L], 10, 22 + L * 17);
  };

  TT.startTracking();
  return 'installed';
})();
