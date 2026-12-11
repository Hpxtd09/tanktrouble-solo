/* TankTrouble in-page autopilot.
 *
 * Runs entirely inside the game page: reads ground truth through the adapter
 * (window.__tt), decides 20 times a second in JavaScript, and drives the real
 * game with synthetic mouse events. Paste adapter.js first, then this file:
 *
 *   __auto.start()   // begin driving (also starts tracking + overlay)
 *   __auto.stop()
 *   __auto.status()  // {running, pid, round, mode, ticks}
 *
 * This is the browser port of policies/hunter.py + policies/planner.py: aim and
 * fire through walls (bank shots), keep moving while aiming, and roll the real
 * tank dynamics forward against every shell before choosing a dodge.
 */
(function () {
  var TT = window.__tt;
  if (!TT) {
    console.error('[auto] install adapter.js first (window.__tt is missing)');
    return;
  }
  // Re-pasting a newer build replaces a running older one instead of bailing.
  if (window.__auto) {
    try { if (window.__auto.running) window.__auto.stop(); } catch (e) {}
    try { clearInterval(window.__auto.timer); } catch (e) {}
    window.__auto = null;
  }
  try { if (window.__rec && window.__rec.timer) clearInterval(window.__rec.timer); } catch (e) {}
  window.__press = window.__bank = window.__rec = window.__exp = null;

  var TAU = Math.PI * 2;
  function norm(a) {
    a = (a + Math.PI) % TAU;
    if (a < 0) a += TAU;
    return a - Math.PI;
  }
  function hypot(x, y) { return Math.sqrt(x * x + y * y); }

  /* ---------- geometry / physics ---------- */
  var BULLET_SPEED = 375, HIT_RADIUS = 34, BULLET_PAD = 8, MUZZLE = 46;
  var TANK_PAD = 52, BODY_PAD = 30, HIT_PAD = 20;
  // Mouse steering turns much faster than the keyboard tank the Python
  // planner was tuned on: measured ~5.0 rad/s in the live game. Keeping 3.2
  // made every rollout believe it could not turn out of the way, so the
  // "best" plan was often to sit still and take the hit.
  // Measured from ~100s of live telemetry (measure_dynamics.py): the tank
  // accelerates at ~700 u/s^2, tops out near 330 u/s (300 reverse), coasts
  // with a very weak drag (~1) and steers at ~5.8 rad/s. The old 1500/230/6
  // values were wild guesses and made every rollout mispredict where the tank
  // would be, which is why so many dodges still ended in a hit.
  var TURN_RATE = 5.8, ACCEL = 700, VMAX = 330, VMAX_REV = 300, DRAG = 1.0;
  var FIRE_COOLDOWN = 0.30, AIM_TOL = 0.08, MIN_MUZZLE_ROOM = 55;
  var SHOT_DT = 0.06, SHOT_STEPS = 30, SAFETY_STEPS = 45;
  // Own-shot safety: keep simulating our shell long after it left the barrel
  // (7s) and reject the shot if it ever comes back inside SELF_RADIUS of where
  // we are - or of where our current velocity carries us. This is what stops
  // bank shots from killing the tank that fired them.
  var SELF_PAD = 30, SELF_RADIUS = HIT_RADIUS + SELF_PAD;
  var SELF_STEPS = Math.round(7 / SHOT_DT);
  var THREAT_HORIZON = 1.4, DODGE_SPEED = 150;
  // A "yellow" trajectory (slack >= 0) that still grazes inside this extra
  // margin is treated as a warning: steer away from it too, not only from
  // lines that are already on a collision (slack < 0, red).
  var WARN_SLACK = 20;

  function inside(x, y, walls, pad) {
    if (!pad) pad = 0;
    for (var i = 0; i < walls.length; i++) {
      var w = walls[i];
      if (w[0] - pad <= x && x <= w[2] + pad && w[1] - pad <= y && y <= w[3] + pad) return true;
    }
    return false;
  }

  function stepBullet(x, y, vx, vy, dt, walls) {
    var nx = x + vx * dt, ny = y + vy * dt;
    var hx = inside(nx, y, walls, BULLET_PAD);
    var hy = inside(x, ny, walls, BULLET_PAD);
    if (hx) { vx = -vx; nx = x; }
    if (hy) { vy = -vy; ny = y; }
    if (!hx && !hy && inside(nx, ny, walls, BULLET_PAD)) {
      vx = -vx; vy = -vy; nx = x; ny = y;
    }
    return [nx, ny, vx, vy];
  }

  function rectDist(p, r) {
    var dx = Math.max(r[0] - p[0], 0, p[0] - r[2]);
    var dy = Math.max(r[1] - p[1], 0, p[1] - r[3]);
    return hypot(dx, dy);
  }

  function segHitsRect(p, q, r, pad) {
    var x0 = r[0] - pad, y0 = r[1] - pad, x1 = r[2] + pad, y1 = r[3] + pad;
    var dx = q[0] - p[0], dy = q[1] - p[1];
    var t0 = 0, t1 = 1, pp, qq, t;
    var edges = [[-dx, p[0] - x0], [dx, x1 - p[0]], [-dy, p[1] - y0], [dy, y1 - p[1]]];
    for (var e = 0; e < 4; e++) {
      pp = edges[e][0]; qq = edges[e][1];
      if (Math.abs(pp) < 1e-9) {
        if (qq < 0) return false;
      } else {
        t = qq / pp;
        if (pp < 0) {
          if (t > t1) return false;
          t0 = Math.max(t0, t);
        } else {
          if (t < t0) return false;
          t1 = Math.min(t1, t);
        }
      }
    }
    return t0 <= t1;
  }

  function clearLine(p, q, walls, pad, strict) {
    for (var i = 0; i < walls.length; i++) {
      var w = walls[i];
      var d = pad;
      if (!strict) d = Math.min(pad, Math.min(rectDist(p, w), rectDist(q, w)));
      if (segHitsRect(p, q, w, d)) return false;
    }
    return true;
  }

  function WallIndex(walls, cell) {
    this.cell = cell || 200;
    this.buckets = {};
    for (var i = 0; i < walls.length; i++) {
      var w = walls[i];
      for (var a = Math.floor(w[0] / this.cell); a <= Math.floor(w[2] / this.cell); a++) {
        for (var b = Math.floor(w[1] / this.cell); b <= Math.floor(w[3] / this.cell); b++) {
          var k = a + ',' + b;
          (this.buckets[k] || (this.buckets[k] = [])).push(w);
        }
      }
    }
  }
  WallIndex.prototype.near = function (x, y, pad) {
    var c = this.cell, out = [];
    for (var i = Math.floor((x - pad) / c); i <= Math.floor((x + pad) / c); i++) {
      for (var j = Math.floor((y - pad) / c); j <= Math.floor((y + pad) / c); j++) {
        var b = this.buckets[i + ',' + j];
        if (b) out = out.concat(b);
      }
    }
    return out;
  };
  // memoised variant; rollouts ask the same neighbourhoods over and over
  WallIndex.prototype.nearCached = function (cache, x, y, pad) {
    var c = this.cell;
    var key = Math.floor((x - pad) / c) + ',' + Math.floor((x + pad) / c) + ',' +
              Math.floor((y - pad) / c) + ',' + Math.floor((y + pad) / c);
    var hit = cache[key];
    if (hit === undefined) hit = cache[key] = this.near(x, y, pad);
    return hit;
  };

  /* ---------- coarse maze graph (BFS navigation) ---------- */
  function Grid(walls, map, maze) {
    if (maze && maze.present && maze.present.length) {
      this.tile = maze.tile;
      this.x0 = maze.x0; this.y0 = maze.y0;
      this.nx = maze.width; this.ny = maze.height;
      this.present = maze.present;
    } else {
      this.tile = 200;
      this.x0 = map.x0; this.y0 = map.y0;
      this.nx = Math.max(1, Math.round((map.x1 - map.x0) / 200));
      this.ny = Math.max(1, Math.round((map.y1 - map.y0) / 200));
      this.present = null;
    }
    this.walls = walls;
    this.okCache = {};
    this.adj = {};
    for (var i = 0; i < this.nx; i++) {
      for (var j = 0; j < this.ny; j++) {
        if (!this.ok(i, j)) continue;
        var c = this.center(i, j);
        var dirs = [[1, 0], [0, 1], [1, 1], [1, -1]];
        for (var d = 0; d < 4; d++) {
          var i2 = i + dirs[d][0], j2 = j + dirs[d][1];
          if (!this.ok(i2, j2)) continue;
          var c2 = this.center(i2, j2);
          if (!clearLine(c, c2, walls, TANK_PAD, true)) continue;
          if (dirs[d][0] && dirs[d][1] &&
              !(clearLine(c, this.center(i2, j), walls, TANK_PAD, true) &&
                clearLine(c, this.center(i, j2), walls, TANK_PAD, true))) continue;
          (this.adj[i + ',' + j] || (this.adj[i + ',' + j] = [])).push([i2, j2]);
          (this.adj[i2 + ',' + j2] || (this.adj[i2 + ',' + j2] = [])).push([i, j]);
        }
      }
    }
  }
  Grid.prototype.center = function (i, j) {
    return [this.x0 + this.tile * (i + 0.5), this.y0 + this.tile * (j + 0.5)];
  };
  Grid.prototype.cellOf = function (x, y) {
    var i = Math.floor((x - this.x0) / this.tile);
    var j = Math.floor((y - this.y0) / this.tile);
    return [Math.min(this.nx - 1, Math.max(0, i)), Math.min(this.ny - 1, Math.max(0, j))];
  };
  Grid.prototype.ok = function (i, j) {
    var k = i + ',' + j;
    var hit = this.okCache[k];
    if (hit !== undefined) return hit;
    var good = i >= 0 && i < this.nx && j >= 0 && j < this.ny &&
      (this.present ? !!(this.present[i] && this.present[i][j]) : true);
    if (good) {
      var c = this.center(i, j);
      good = !inside(c[0], c[1], this.walls, TANK_PAD);
    }
    this.okCache[k] = good;
    return good;
  };
  Grid.prototype.path = function (src, dst) {
    var sk = src[0] + ',' + src[1], dk = dst[0] + ',' + dst[1];
    if (!this.adj[sk] || !this.adj[dk]) return [];
    var prev = {}, seen = {}, q = [sk], head = 0;
    seen[sk] = true;
    while (head < q.length) {
      var c = q[head++];
      if (c === dk) break;
      var ns = this.adj[c] || [];
      for (var n = 0; n < ns.length; n++) {
        var nk = ns[n][0] + ',' + ns[n][1];
        if (!seen[nk]) { seen[nk] = true; prev[nk] = c; q.push(nk); }
      }
    }
    if (!seen[dk]) return [];
    var out = [], cur = dk;
    while (cur !== undefined) {
      var p = cur.split(',');
      out.push([+p[0], +p[1]]);
      cur = prev[cur];
    }
    return out.reverse();
  };

  /* ---------- receding-horizon dodge planner (port of planner.py) ---------- */
  var P_DT = 0.05, P_SUB = 3, P_SUB_DT = P_DT / P_SUB;
  var P_HORIZON = 1.5, P_DIRS = 24, P_EXTEND_K = 6, P_EXTEND_DIRS = 8;
  var P_SWITCH = [6, 12], STILL_BONUS = 7, WALL_BONUS = 15, ROOM_WEIGHT = 0.25;
  // Reaction lag: the mouse steering needs ~2 sub-steps (33ms) before the tank
  // actually starts turning. Modelling it stops the planner from believing it
  // can snap out of the way of a close shell, which was the optimistic
  // assumption behind most of the deaths that happened while already dodging.
  var P_LAG = 2;
  var P_STEPS = Math.round(P_HORIZON / P_DT);

  function rollout(x, y, rot, v, segs, index, cache, steps) {
    var out = [], si = 0, lag = P_LAG;
    for (var step = 0; step < steps; step++) {
      while (si + 1 < segs.length && segs[si + 1][0] <= step) si++;
      var heading = segs[si][1], thr = segs[si][2];
      for (var k = 0; k < P_SUB; k++) {
        // While the reaction lag is draining the tank keeps its current facing
        // (throttle still applies), then the commanded heading takes over.
        var err = lag > 0 ? 0 : norm(heading - rot);
        var turn = Math.max(-TURN_RATE * P_SUB_DT, Math.min(TURN_RATE * P_SUB_DT, err));
        rot = norm(rot + turn);
        if (lag > 0) lag--;
        if (thr > 0) v = Math.min(VMAX, v + ACCEL * P_SUB_DT);
        else if (thr < 0) v = Math.max(-VMAX_REV, v - ACCEL * P_SUB_DT);
        else v -= v * Math.min(1, DRAG * P_SUB_DT);
        var nx = x + Math.cos(rot) * v * P_SUB_DT;
        var ny = y + Math.sin(rot) * v * P_SUB_DT;
        var near = index.nearCached(cache, nx, ny, 60);
        if (inside(nx, ny, near, BODY_PAD)) {
          if (!inside(nx, y, near, BODY_PAD)) { x = nx; v = 0; }
          else if (!inside(x, ny, near, BODY_PAD)) { y = ny; v = 0; }
          else v = 0;
        } else { x = nx; y = ny; }
      }
      out.push([x, y]);
    }
    return out;
  }

  function clearanceNeeded(t) { return HIT_RADIUS + 10 + 60 * t; }
  var NEED = [];
  for (var ni = 0; ni < P_STEPS; ni++) NEED[ni] = clearanceNeeded((ni + 1) * P_DT);

  function roomFrom(index, cache, x, y) {
    var best = 0;
    for (var k = 0; k < 8; k++) {
      var a = k * Math.PI / 4, dx = Math.cos(a), dy = Math.sin(a);
      var ds = [40, 80, 120, 150];
      for (var q = 0; q < 4; q++) {
        var px = x + dx * ds[q], py = y + dy * ds[q];
        if (inside(px, py, index.nearCached(cache, px, py, 60), BODY_PAD)) break;
        best = Math.max(best, ds[q]);
      }
    }
    return best;
  }

  // predicted shell positions at decision steps: shells[i] = [[x,y], ...]
  function predictShells(projectiles, myId, mePos, index, cache) {
    var out = [], reach = BULLET_SPEED * (P_STEPS + 2) * P_DT + 200 + HIT_RADIUS;
    for (var i = 0; i < projectiles.length; i++) {
      var b = projectiles[i];
      if (b.owner === myId && b.age < 0.25) continue;
      if (hypot(b.vx, b.vy) < 50) continue;
      if (hypot(b.x - mePos[0], b.y - mePos[1]) > reach) continue;
      var x = b.x, y = b.y, vx = b.vx, vy = b.vy, pts = [], r;
      for (var s = 0; s < P_STEPS; s++) {
        for (var k = 0; k < P_SUB; k++) {
          r = stepBullet(x, y, vx, vy, P_SUB_DT, index.nearCached(cache, x, y, 60));
          x = r[0]; y = r[1]; vx = r[2]; vy = r[3];
        }
        pts.push([x, y]);
      }
      out.push({ id: b.id, pts: pts, x: b.x, y: b.y, vx: b.vx, vy: b.vy });
    }
    return out;
  }

  function scoreCandidate(track, shellPts) {
    var first = P_STEPS + 1, soft = 1e9;
    for (var s = 0; s < shellPts.length; s++) {
      var pts = shellPts[s], sp = 1e9;
      for (var i = 0; i < P_STEPS; i++) {
        var dx = track[i][0] - pts[i][0], dy = track[i][1] - pts[i][1];
        var d = Math.sqrt(dx * dx + dy * dy);
        if (d < HIT_RADIUS + HIT_PAD && i + 1 < first) first = i + 1;
        if (d - NEED[i] < sp) sp = d - NEED[i];
      }
      if (sp < soft) soft = sp;
    }
    return [first, soft];
  }

  function Planner() { this.last = null; this.info = {}; this.track = null; this.segs = null; }

  Planner.prototype.plan = function (mePos, rot, v, index, cache, shells, last) {
    var steps = P_STEPS, x = mePos[0], y = mePos[1];
    var cands = [], k, h, t;
    for (k = 0; k < P_DIRS; k++) {
      h = norm(rot + k * TAU / P_DIRS);
      for (t = 1; t >= -1; t -= 2) cands.push([[0, h, t]]);
    }
    cands.push([[0, rot, 0]]);

    var tracks = [], first = [], soft = [], i;
    for (i = 0; i < cands.length; i++) {
      tracks.push(rollout(x, y, rot, v, cands[i], index, cache, steps));
    }
    for (i = 0; i < cands.length; i++) {
      var sc = scoreCandidate(tracks[i], shells.map(function (s) { return s.pts; }));
      first.push(sc[0]); soft.push(sc[1]);
    }
    // wall-at-end penalty and a bonus for repeating the previous command
    for (i = 0; i < cands.length; i++) {
      var e = tracks[i][steps - 1];
      if (inside(e[0], e[1], index.nearCached(cache, e[0], e[1], 60), BODY_PAD + 25)) soft[i] -= WALL_BONUS;
      soft[i] -= ROOM_WEIGHT * Math.max(0, 130 - roomFrom(index, cache, e[0], e[1]));
      if (last) {
        var c0 = cands[i][0];
        if (c0[2] === last[1] && Math.abs(norm(c0[1] - last[0])) < 0.2) soft[i] += STILL_BONUS;
      }
    }
    // second leg for the best few constant manoeuvres
    var order = [];
    for (i = 0; i < cands.length; i++) order.push(i);
    order.sort(function (a, b) {
      return first[b] - first[a] || soft[b] - soft[a];
    });
    var extra = [], base = [];
    for (var oi = 0; oi < Math.min(P_EXTEND_K, order.length); oi++) {
      var bi = order[oi];
      for (var sw = 0; sw < P_SWITCH.length; sw++) {
        var swi = P_SWITCH[sw];
        if (swi >= steps) continue;
        for (k = 0; k < P_EXTEND_DIRS; k++) {
          h = k * TAU / P_EXTEND_DIRS;
          for (t = 1; t >= -1; t -= 2) {
            var seg = cands[bi].concat([[swi, h, t]]);
            extra.push(seg); base.push(bi);
          }
        }
      }
    }
    for (i = 0; i < extra.length; i++) {
      var tr = rollout(x, y, rot, v, extra[i], index, cache, steps);
      var sc2 = scoreCandidate(tr, shells.map(function (s) { return s.pts; }));
      var e2 = tr[steps - 1];
      var so = sc2[1];
      if (inside(e2[0], e2[1], index.nearCached(cache, e2[0], e2[1], 60), BODY_PAD + 25)) so -= WALL_BONUS;
      so -= ROOM_WEIGHT * Math.max(0, 130 - roomFrom(index, cache, e2[0], e2[1]));
      cands.push(extra[i]); tracks.push(tr); first.push(sc2[0]); soft.push(so);
    }

    var best = 0;
    for (i = 1; i < cands.length; i++) {
      if (first[i] > first[best] || (first[i] === first[best] && soft[i] > soft[best])) best = i;
    }
    var survivable = 0;
    for (i = 0; i < first.length; i++) if (first[i] > steps) survivable++;
    var hitBy = null, hitT = null;
    if (first[best] <= steps) {
      var bestT = tracks[best], bestS = null, bt = steps + 1;
      for (var s2 = 0; s2 < shells.length; s2++) {
        var ps = shells[s2].pts;
        for (var ii = 0; ii < steps; ii++) {
          if (hypot(bestT[ii][0] - ps[ii][0], bestT[ii][1] - ps[ii][1]) < HIT_RADIUS + HIT_PAD) {
            if (ii < bt) { bt = ii; bestS = shells[s2]; }
            break;
          }
        }
      }
      if (bestS) { hitBy = bestS.id; hitT = (bt + 1) * P_DT; }
    }
    this.info = {
      t_hit: first[best] <= steps ? first[best] * P_DT : null,
      survivable: survivable, cands: cands.length, shells: shells.length,
      soft: soft[best], hit_by: hitBy, hit_t: hitT
    };
    this.track = tracks[best];
    this.segs = cands[best];
    this.last = [cands[best][0][1], cands[best][0][2]];
    return this.last;
  };

  /* ---------- the policy ---------- */
  function Policy() {
    this.reset();
    this.wallsKey = null;
    this.index = null;
    this.grid = null;
    this.planner = new Planner();
    this.cache = {};
    this.lastFire = -10;
    this.shot = null;
    this.shotUntil = 0;
    this.shotKeep = 0;
    this.escapeUntil = 0;
    this.escapeDir = 0;
    this.trail = [];
    this.mode = 'init';
    this.dbgPaths = [];
    this.dbgThreats = 0;
    this.dbgWarns = 0;
    this.selfBlock = 0;
  }
  Policy.prototype.reset = function () {
    this.lastFire = -10; this.shot = null; this.shotUntil = 0; this.shotKeep = 0;
    this.trail = []; this.prevPos = null; this.prevT = null;
  };

  Policy.prototype.freeRun = function (mePos, dir, limit) {
    var dx = Math.cos(dir), dy = Math.sin(dir), d = 0, step, x, y;
    while (d < limit) {
      step = d < limit - 10 ? 10 : limit - d;
      d += step;
      x = mePos[0] + dx * d; y = mePos[1] + dy * d;
      if (inside(x, y, this.index.nearCached(this.cache, x, y, 60), BODY_PAD)) return d - step;
    }
    return limit;
  };

  Policy.prototype.muzzleOk = function (mePos, heading) {
    var x = mePos[0] + Math.cos(heading) * MUZZLE;
    var y = mePos[1] + Math.sin(heading) * MUZZLE;
    var near = this.index.near(x, y, 60);
    if (inside(x, y, near, BULLET_PAD)) return false;
    for (var k = 1; k <= 3; k++) {
      var px = mePos[0] + Math.cos(heading) * (MUZZLE + k * MIN_MUZZLE_ROOM / 3);
      var py = mePos[1] + Math.sin(heading) * (MUZZLE + k * MIN_MUZZLE_ROOM / 3);
      if (inside(px, py, this.index.near(px, py, 40), BULLET_PAD)) return false;
    }
    return true;
  };

  // Long-horizon check on the shot we are about to take right now: fire the
  // shell in our head for up to 7s of real bounces and refuse if it ever comes
  // back near us. The short checks in traceShot/killZone only look 1.8-2.7s
  // ahead, which is why long bank shots used to come home and kill us.
  Policy.prototype.selfDanger = function (mePos, heading) {
    if (!this.muzzleOk(mePos, heading)) return true;
    var x = mePos[0] + Math.cos(heading) * MUZZLE;
    var y = mePos[1] + Math.sin(heading) * MUZZLE;
    var vx = Math.cos(heading) * BULLET_SPEED, vy = Math.sin(heading) * BULLET_SPEED;
    var ov = this.ownVel || [0, 0], r;
    for (var i = 0; i < SELF_STEPS; i++) {
      r = stepBullet(x, y, vx, vy, SHOT_DT, this.index.near(x, y, 60));
      x = r[0]; y = r[1]; vx = r[2]; vy = r[3];
      var t = (i + 1) * SHOT_DT;
      if (t < 0.4) continue;
      if (hypot(x - mePos[0], y - mePos[1]) < SELF_RADIUS) return true;
      // also reject if it meets where our current motion is taking us (capped
      // at 1.2s: past that we have no idea where we will be)
      var sw = Math.min(t, 1.2);
      if (hypot(x - (mePos[0] + ov[0] * sw), y - (mePos[1] + ov[1] * sw)) < SELF_RADIUS) return true;
    }
    return false;
  };

  Policy.prototype.traceShot = function (mePos, heading, enemies, steps, radius) {
    if (!this.muzzleOk(mePos, heading)) return null;
    var rad = radius || HIT_RADIUS;
    var x = mePos[0] + Math.cos(heading) * MUZZLE;
    var y = mePos[1] + Math.sin(heading) * MUZZLE;
    var vx = Math.cos(heading) * BULLET_SPEED, vy = Math.sin(heading) * BULLET_SPEED;
    var r;
    for (var i = 0; i < steps; i++) {
      r = stepBullet(x, y, vx, vy, SHOT_DT, this.index.near(x, y, 60));
      x = r[0]; y = r[1]; vx = r[2]; vy = r[3];
      for (var e = 0; e < enemies.length; e++) {
        if (hypot(enemies[e].x - x, enemies[e].y - y) < rad) return (i + 1) * SHOT_DT;
      }
      if (i * SHOT_DT > 0.35 && hypot(x - mePos[0], y - mePos[1]) < SELF_RADIUS) return null;
    }
    return null;
  };

  // A shot that does not hit cleanly but passes close enough to force a dodge
  // still earns pressure: the AI has to break its own aim to get out of the
  // way. Self-hit safety is unchanged.
  Policy.prototype.threaten = function (mePos, heading, enemies) {
    if (!this.muzzleOk(mePos, heading)) return false;
    return this.traceShot(mePos, heading, enemies, SAFETY_STEPS, HIT_RADIUS + 42) !== null;
  };

  Policy.prototype.shootable = function (mePos, heading, enemies) {
    if (!this.muzzleOk(mePos, heading)) return false;
    if (this.traceShot(mePos, heading, enemies, SAFETY_STEPS) === null) return false;
    var ok = 0;
    if (this.traceShot(mePos, heading + 0.03, enemies, SAFETY_STEPS) !== null) ok++;
    if (this.traceShot(mePos, heading - 0.03, enemies, SAFETY_STEPS) !== null) ok++;
    return ok >= 1;
  };

  Policy.prototype.escapePoints = function (e) {
    var pts = [[e.x, e.y]];
    if (this.grid) {
      var cell = this.grid.cellOf(e.x, e.y);
      var ns = this.grid.adj[cell[0] + ',' + cell[1]] || [];
      for (var i = 0; i < ns.length; i++) pts.push(this.grid.center(ns[i][0], ns[i][1]));
    }
    return pts;
  };

  Policy.prototype.killZone = function (mePos, heading, enemies) {
    if (!this.muzzleOk(mePos, heading)) return [0, 0, null];
    var x = mePos[0] + Math.cos(heading) * MUZZLE;
    var y = mePos[1] + Math.sin(heading) * MUZZLE;
    var vx = Math.cos(heading) * BULLET_SPEED, vy = Math.sin(heading) * BULLET_SPEED;
    var pts = [], i, e;
    for (e = 0; e < enemies.length; e++) pts = pts.concat(this.escapePoints(enemies[e]));
    var covered = {}, nc = 0, r;
    for (i = 0; i < SHOT_STEPS; i++) {
      r = stepBullet(x, y, vx, vy, SHOT_DT, this.index.near(x, y, 60));
      x = r[0]; y = r[1]; vx = r[2]; vy = r[3];
      for (var k = 0; k < pts.length; k++) {
        if (hypot(pts[k][0] - x, pts[k][1] - y) < HIT_RADIUS) {
          if (!covered[k]) { covered[k] = true; nc++; }
          if (k === 0) return [1, nc, (i + 1) * SHOT_DT];
        }
      }
      if (i * SHOT_DT > 0.35 && hypot(x - mePos[0], y - mePos[1]) < SELF_RADIUS) return [0, 0, null];
    }
    return [0, nc, null];
  };

  // One-bounce bank shots, solved from the relative geometry instead of
  // brute force: mirror the enemy across a wall face, and the straight line
  // from our muzzle to that mirror image is exactly the ricochet path. Only
  // the faces that actually separate us from the enemy, with the crossing
  // point inside the face span and both legs clear, survive.
  function clearExcept(p, q, walls, pad, skip) {
    for (var i = 0; i < walls.length; i++) {
      if (i === skip) continue;
      var w = walls[i];
      if (segHitsRect(p, q, w, Math.min(pad, Math.min(rectDist(p, w), rectDist(q, w))))) {
        return false;
      }
    }
    return true;
  }

  Policy.prototype.bankCands = function (mePos, enemies) {
    var out = [], walls = this.walls, px = mePos[0], py = mePos[1];
    for (var e = 0; e < enemies.length; e++) {
      var ex = enemies[e].x, ey = enemies[e].y;
      for (var i = 0; i < walls.length; i++) {
        var w = walls[i];
        var faces = [
          [0, w[0], w[1], w[3]], [1, w[2], w[1], w[3]],
          [2, w[1], w[0], w[2]], [3, w[3], w[0], w[2]]
        ];
        for (var f = 0; f < faces.length; f++) {
          var vertical = faces[f][0] < 2, line = faces[f][1];
          var lo = faces[f][2], hi = faces[f][3];
          // A ricochet off this face only exists when we and the enemy are on
          // the same side of it; the mirror image then sits on the far side and
          // the straight line to it crosses the face at the bounce point.
          if (vertical ? (px - line) * (ex - line) <= 0 : (py - line) * (ey - line) <= 0) continue;
          var mx = vertical ? 2 * line - ex : ex;
          var my = vertical ? ey : 2 * line - ey;
          var den = vertical ? (mx - px) : (my - py);
          if (Math.abs(den) < 1e-6) continue;
          var s = (line - (vertical ? px : py)) / den;
          if (!(s > 0.03 && s < 0.97)) continue;
          var bx = px + s * (mx - px), by = py + s * (my - py);
          var span = vertical ? by : bx;
          if (span < lo - 1 || span > hi + 1) continue;
          if (!clearExcept(px, py, bx, by, walls, BULLET_PAD, i)) continue;
          if (!clearExcept(bx, by, ex, ey, walls, BULLET_PAD, i)) continue;
          var ang = Math.atan2(by - py, bx - px);
          out.push(ang, ang + 0.02, ang - 0.02);
        }
      }
    }
    return out;
  };

  Policy.prototype.planShot = function (me, mePos, enemies, vel, t) {
    if (t < this.shotUntil && this.shot !== null) return this.shot;
    this.shotUntil = t + 0.15;
    if (this.shot !== null) this.lastShot = this.shot;
    var cands = [], e, d, tt, v;
    for (e = 0; e < enemies.length; e++) {
      d = hypot(enemies[e].x - mePos[0], enemies[e].y - mePos[1]);
      tt = Math.min(1, d / BULLET_SPEED);
      v = vel[enemies[e].id] || [0, 0];
      cands.push(Math.atan2(enemies[e].y + v[1] * tt - mePos[1],
                            enemies[e].x + v[0] * tt - mePos[0]));
      cands.push(Math.atan2(enemies[e].y - mePos[1], enemies[e].x - mePos[0]));
    }
    for (var k = -14; k <= 14; k++) cands.push(me.rot + k * 0.12);
    for (var k2 = 0; k2 < 24; k2++) cands.push(k2 * Math.PI * 2 / 24);
    cands = cands.concat(this.bankCands(mePos, enemies));

    var scored = [];
    for (e = 0; e < cands.length; e++) {
      var kz = this.killZone(mePos, cands[e], enemies);
      if (kz[0] || kz[1] >= 2) {
        scored.push([kz[0] * 3 + kz[1] - (kz[2] || 1.3) * 0.5, cands[e]]);
      }
    }
    scored.sort(function (a, b) { return b[0] - a[0]; });
    this.shot = null;
    var offs = [0, 0.04, -0.04, 0.07, -0.07];
    for (var i = 0; i < Math.min(4, scored.length); i++) {
      for (var o = 0; o < offs.length; o++) {
        var cand = scored[i][1] + offs[o];
        if (this.shootable(mePos, cand, enemies)) {
          this.shot = cand;
          this.shotKeep = t + 0.45;
          return this.shot;
        }
      }
    }
    if (t < this.shotKeep && this.lastShot !== undefined) {
      this.shot = this.lastShot;
      return this.shot;
    }
    return null;
  };

  Policy.prototype.throttleFor = function (me, mePos, moveDir, heading) {
    var dirs = [[1, heading], [-1, norm(heading + Math.PI)]];
    for (var i = 0; i < 2; i++) {
      if (Math.cos(dirs[i][1] - moveDir) > 0.3 &&
          this.freeRun(mePos, dirs[i][1], 80) >= 50) return dirs[i][0];
    }
    if (this.freeRun(mePos, heading, 80) >= 50) return 1;
    if (this.freeRun(mePos, norm(heading + Math.PI), 80) >= 50) return -1;
    return 0;
  };

  Policy.prototype.engagePoint = function (mePos, tgt) {
    if (!this.grid) return tgt;
    var here = this.grid.cellOf(mePos[0], mePos[1]);
    var seen = {}, q = [here], head = 0;
    seen[here[0] + ',' + here[1]] = true;
    while (head < q.length) {
      var cell = q[head++], c = this.grid.center(cell[0], cell[1]);
      if (clearLine(c, tgt, this.walls, BULLET_PAD, false)) return c;
      var ns = this.grid.adj[cell[0] + ',' + cell[1]] || [];
      for (var i = 0; i < ns.length; i++) {
        var nk = ns[i][0] + ',' + ns[i][1];
        if (!seen[nk]) { seen[nk] = true; q.push(ns[i]); }
      }
    }
    return tgt;
  };

  Policy.prototype.towards = function (mePos, goal) {
    var direct = Math.atan2(goal[1] - mePos[1], goal[0] - mePos[0]);
    if (!this.grid) return this.pickFree(mePos, direct);
    var path = this.grid.path(this.grid.cellOf(mePos[0], mePos[1]),
                              this.grid.cellOf(goal[0], goal[1]));
    if (!path.length) return this.pickFree(mePos, direct);
    for (var i = path.length - 1; i >= 1; i--) {
      var c = this.grid.center(path[i][0], path[i][1]);
      if (clearLine(mePos, c, this.walls, TANK_PAD, true)) {
        return [Math.atan2(c[1] - mePos[1], c[0] - mePos[0]), true];
      }
    }
    var c0 = this.grid.center(path[0][0], path[0][1]);
    if (hypot(c0[0] - mePos[0], c0[1] - mePos[1]) > 25) {
      return [Math.atan2(c0[1] - mePos[1], c0[0] - mePos[0]), true];
    }
    var nxt = this.grid.center(path[Math.min(1, path.length - 1)][0],
                               path[Math.min(1, path.length - 1)][1]);
    return this.pickFree(mePos, Math.atan2(nxt[1] - mePos[1], nxt[0] - mePos[0]));
  };

  Policy.prototype.nearestCrate = function (mePos, crates) {
    var best = null, bd = 1e9;
    for (var i = 0; i < crates.length; i++) {
      var c = crates[i], d = hypot(c.x - mePos[0], c.y - mePos[1]);
      if (d < bd) { bd = d; best = [c.x, c.y]; }
    }
    return best;
  };

  Policy.prototype.pickFree = function (mePos, heading) {    var offs = [0, 0.4, -0.4, 0.8, -0.8, 1.2, -1.2, 1.6, -1.6, 2.2, -2.2, Math.PI];
    for (var strict = 1; strict >= 0; strict--) {
      for (var i = 0; i < offs.length; i++) {
        var h = heading + offs[i];
        var q = [mePos[0] + Math.cos(h) * 140, mePos[1] + Math.sin(h) * 140];
        if (clearLine(mePos, q, this.walls, TANK_PAD, !!strict)) return [h, true];
      }
    }
    return [heading, false];
  };

  Policy.prototype.drive = function (me, heading, throttle) {
    if (throttle <= 0) return { heading: heading, throttle: 0, fire: false };
    var err = norm(heading - me.rot);
    if (Math.abs(err) > 0.6) {
      if (me.canReverse && Math.abs(err) > 2.2) {
        return { heading: norm(heading + Math.PI), throttle: -1, fire: false };
      }
      return { heading: heading, throttle: 0, fire: false };
    }
    return { heading: heading, throttle: 1, fire: false };
  };

  Policy.prototype.cruise = function (me, mePos) {
    var hs = [me.rot, norm(me.rot + Math.PI)];
    for (var i = 0; i < 2; i++) {
      if (this.freeRun(mePos, hs[i], 70) >= 55) return i === 0 ? 1 : -1;
    }
    return 0;
  };

  Policy.prototype.strafe = function (me, mePos, enemy, shot, fire) {
    var line = Math.atan2(mePos[1] - enemy.y, mePos[0] - enemy.x);
    var best = null, sides = [line + Math.PI / 2, line - Math.PI / 2];
    for (var i = 0; i < 2; i++) {
      var fr = this.freeRun(mePos, sides[i], 110);
      if (best === null || fr > best[0]) best = [fr, sides[i]];
    }
    if (best[0] < 25) return null;
    var heading = shot !== null ? shot : Math.atan2(enemy.y - mePos[1], enemy.x - mePos[0]);
    return { heading: heading, throttle: this.throttleFor(me, mePos, best[1], heading), fire: fire };
  };

  Policy.prototype.predict = function (projectiles, myId, mePos, horizon) {
    var out = [], steps = Math.round(horizon / 0.02), reach = BULLET_SPEED * horizon + 200 + HIT_RADIUS;
    for (var i = 0; i < projectiles.length; i++) {
      var b = projectiles[i];
      if (b.owner === myId && b.age < 0.25) continue;
      if (hypot(b.vx, b.vy) < 50) continue;
      if (hypot(b.x - mePos[0], b.y - mePos[1]) > reach) continue;
      var x = b.x, y = b.y, vx = b.vx, vy = b.vy, pts = [[x, y]], r;
      for (var s = 0; s < steps; s++) {
        r = stepBullet(x, y, vx, vy, 0.02, this.index.near(x, y, 60));
        x = r[0]; y = r[1]; vx = r[2]; vy = r[3];
        pts.push([x, y]);
      }
      out.push({ id: b.id, pts: pts });
    }
    return out;
  };

  // slack = distance - margin(t); negative means it comes too close for the
  // prediction error that far ahead
  function pathSlack(pts, px, py) {
    var best = 1e9, bestT = 0;
    for (var i = 0; i < pts.length; i++) {
      var t = i * 0.02;
      var d = hypot(pts[i][0] - px, pts[i][1] - py);
      var s = d - (25 + 130 * t);
      if (s < best) { best = s; bestT = t; }
    }
    return best;
  }

  // Our own swept position over the same 0.02s steps: a shell can pass far
  // from where we stand right now yet still be hit once we drive. Comparing
  // each shell against this sweep is what catches "drove into a yellow line".
  function ownSweep(px, py, rot, speed, n) {
    var out = [], dx = Math.cos(rot) * speed, dy = Math.sin(rot) * speed;
    for (var i = 0; i < n; i++) out.push([px + dx * i * 0.02, py + dy * i * 0.02]);
    return out;
  }

  function sweptSlack(pts, own) {
    var best = 1e9, n = Math.min(pts.length, own.length);
    for (var i = 0; i < n; i++) {
      var t = i * 0.02;
      var d = hypot(pts[i][0] - own[i][0], pts[i][1] - own[i][1]);
      var s = d - (25 + 130 * t);
      if (s < best) best = s;
    }
    return best;
  }

  Policy.prototype.dodge = function (me, mePos, shells, enemies) {
    var t = this.now;
    var pr = this.planner.plan(mePos, me.rot, this.ownSpeed, this.index, this.cache,
                               shells, this.planner.last);
    this.dbgPlanner = this.planner.info;
    this.dbgPlanTrack = this.planner.track;
    return { heading: pr[0], throttle: pr[1], fire: false };
  };

  Policy.prototype.step = function (obs) {
    if (obs.reset) this.reset();
    var me = obs.you;
    if (!me.alive) return { heading: me.rot, throttle: 0, fire: false };

    var key = obs.walls.map(function (w) {
      return w.map(function (v) { return Math.round(v); }).join(',');
    }).join(';');
    if (key !== this.wallsKey) {
      this.wallsKey = key;
      this.walls = obs.walls;
      this.index = new WallIndex(obs.walls);
      this.grid = new Grid(obs.walls, obs.map, obs.maze);
      this.cache = {};
    }

    var t = obs.t;
    this.now = t;
    var mePos = [me.x, me.y];
    var enemies = obs.tanks.filter(function (k) { return k.id !== me.id && k.alive; });
    var vel = {};
    for (var i = 0; i < obs.tanks.length; i++) {
      var k = obs.tanks[i];
      if (k.vx !== undefined && hypot(k.vx, k.vy) > 1) vel[k.id] = [k.vx, k.vy];
    }

    // remember our own signed speed for the rollout start state
    var dt = this.prevT !== null ? t - this.prevT : 0;
    this.ownSpeed = 0;
    this.ownVel = [0, 0];
    if (this.prevPos && dt > 0.005 && dt < 0.5) {
      var ovx = (me.x - this.prevPos[0]) / dt, ovy = (me.y - this.prevPos[1]) / dt;
      this.ownSpeed = ovx * Math.cos(me.rot) + ovy * Math.sin(me.rot);
      this.ownVel = [ovx, ovy];
    }
    this.prevPos = [me.x, me.y]; this.prevT = t;

    var paths = this.predict(obs.projectiles, me.id, mePos, THREAT_HORIZON);
    // Where we will be if we keep doing what we are doing; shells are scored
    // against this swept path, so a line we would drive into is a threat even
    // when it currently passes well clear of the tank.
    var sweep = ownSweep(mePos[0], mePos[1], me.rot, this.ownSpeed,
                         paths.length ? paths[0].pts.length : 50);
    var threats = [], warns = [];
    for (i = 0; i < paths.length; i++) {
      var sl = Math.min(pathSlack(paths[i].pts, mePos[0], mePos[1]),
                        sweptSlack(paths[i].pts, sweep));
      paths[i].slack = sl;
      if (sl < 0) threats.push(paths[i]);
      else if (sl < WARN_SLACK) warns.push(paths[i]);
    }
    var threatById = {}, warnById = {};
    for (i = 0; i < threats.length; i++) threatById[threats[i].id] = true;
    for (i = 0; i < warns.length; i++) warnById[warns[i].id] = true;

    this.dbgPaths = paths.map(function (p) {
      var samp = [];
      for (var s = 0; s < p.pts.length; s += 3) samp.push(p.pts[s]);
      return { threat: !!threatById[p.id], warn: !!warnById[p.id], pts: samp };
    });
    this.dbgThreats = threats.length;
    this.dbgWarns = warns.length;

    var canFire = (t - this.lastFire) > FIRE_COOLDOWN;
    var shot = enemies.length ? this.planShot(me, mePos, enemies, vel, t) : null;
    this.dbgShot = shot;
    // Firing is worth doing any tick the barrel already points at a clean shot,
    // exactly like hunter.py: waiting to line up on the *planned* heading meant
    // we almost never pulled the trigger.
    var fire = false, cleanFire = false;
    var selfRisk = !!(enemies.length && canFire && this.selfDanger(mePos, me.rot));
    if (selfRisk) this.selfBlock++;
    if (enemies.length && canFire && !selfRisk) {
      // A clean hit is always worth taking. A mere pressure shot only when we
      // are free to move - while dodging it just adds clutter and return risk.
      if (this.shootable(mePos, me.rot, enemies)) cleanFire = true;
      if (cleanFire || this.threaten(mePos, me.rot, enemies)) {
        fire = true;
        this.lastFire = t;
      }
    }

    // A red line is a predicted collision; a yellow line that still grazes
    // close is a warning. Move away from both, not just from reds.
    if (threats.length || warns.length) {
      this.mode = 'dodge';
      var shells = predictShells(obs.projectiles, me.id, mePos, this.index, this.cache);
      var act = this.dodge(me, mePos, shells, enemies);
      // While dodging only a guaranteed hit is worth the added shell clutter.
      act.fire = fire;
      this.dbgHeading = act.heading;
      return act;
    }

    var target = null;
    if (enemies.length) {
      target = enemies[0];
      for (i = 1; i < enemies.length; i++) {
        if (hypot(enemies[i].x - me.x, enemies[i].y - me.y) <
            hypot(target.x - me.x, target.y - me.y)) target = enemies[i];
      }
    }

    if (target && this.aimedAt(mePos, target)) {
      var st = this.strafe(me, mePos, target, shot, fire);
      if (st) {
        this.mode = 'strafe';
        this.dbgHeading = st.heading;
        return st;
      }
    }

    if (shot !== null && target) {
      this.mode = 'aim';
      var goal = this.engagePoint(mePos, [target.x, target.y]);
      var moveDir = Math.atan2(goal[1] - mePos[1], goal[0] - mePos[0]);
      var out = { heading: shot, throttle: this.throttleFor(me, mePos, moveDir, shot), fire: fire };
      this.dbgHeading = out.heading;
      return out;
    }

    // No kill shot ready and nothing threatening us. A crate is only worth a
    // detour when it is close (or there is no enemy to hunt); otherwise the
    // enemy itself is the objective.
    var crate = obs.crates && obs.crates.length ? this.nearestCrate(mePos, obs.crates) : null;
    var crateDist = crate ? hypot(crate[0] - mePos[0], crate[1] - mePos[1]) : 1e9;
    // Only detour to a crate when there is no enemy chasing us nearby, unless
    // the crate is basically under our tracks.
    var enemyNear = target &&
      hypot(target.x - mePos[0], target.y - mePos[1]) < 250;
    if (crate && crateDist > 40 && (!target || (crateDist < 90 && !enemyNear))) {
      this.mode = 'crate';
      var cd = this.towards(mePos, crate);
      this.dbgHeading = cd[0];
      if (!cd[1]) return { heading: cd[0], throttle: this.cruise(me, mePos), fire: false };
      var ce = norm(cd[0] - me.rot);
      if (Math.abs(ce) > 0.6 && this.freeRun(mePos, norm(me.rot + Math.PI), 80) >= 50) {
        return { heading: cd[0], throttle: -1, fire: false };
      }
      return this.drive(me, cd[0], 1);
    }

    if (this.wedged(t, mePos) && t >= this.escapeUntil) {
      this.escapeUntil = t + 0.8;
      this.escapeDir = this.pickFree(mePos, me.rot + (Math.random() < 0.5 ? 1.6 : -1.6))[0];
    }
    if (t < this.escapeUntil) {
      this.mode = 'escape';
      var ea = this.drive(me, this.escapeDir, 1);
      this.dbgHeading = ea.heading;
      return ea;
    }

    if (!target) {
      this.mode = 'cruise';
      this.dbgHeading = me.rot;
      return { heading: me.rot, throttle: this.cruise(me, mePos), fire: false };
    }

    // Safe and no shot lined up: go and find the enemy. Aim at the tank
    // itself (the grid path routes around walls), not at a holding cell.
    this.mode = 'hunt';
    var tw = this.towards(mePos, [target.x, target.y]);
    this.dbgHeading = tw[0];
    if (!tw[1]) return { heading: tw[0], throttle: this.cruise(me, mePos), fire: false };
    var err = norm(tw[0] - me.rot);
    if (Math.abs(err) > 0.6 && this.freeRun(mePos, norm(me.rot + Math.PI), 80) >= 50) {
      return { heading: tw[0], throttle: -1, fire: false };
    }
    return this.drive(me, tw[0], 1);
  };

  Policy.prototype.aimedAt = function (mePos, enemy) {
    var dx = mePos[0] - enemy.x, dy = mePos[1] - enemy.y;
    var d = hypot(dx, dy);
    if (d < 1) return false;
    var err = norm(Math.atan2(dy, dx) - enemy.rot);
    if (Math.abs(err) > 0.25) return false;
    return clearLine([enemy.x, enemy.y], mePos, this.walls, BULLET_PAD, false);
  };

  Policy.prototype.wedged = function (t, mePos) {
    this.trail.push([t, mePos[0], mePos[1]]);
    while (this.trail.length && t - this.trail[0][0] > 1) this.trail.shift();
    if (this.trail.length < 8) return false;
    return hypot(mePos[0] - this.trail[0][1], mePos[1] - this.trail[0][2]) < 12;
  };

  /* ---------- input: synthetic mouse events into the real game ---------- */
  var canvas = null, lastCursor = null, releaseTimer = 0;

  // TT.inputs already returns viewport (page) pixels - the same coordinates
  // Playwright's mouse.move used - so they go straight into clientX/clientY.
  function moveMouse(x, y) {
    if (!canvas) canvas = TT.game().canvas;
    lastCursor = [x, y];
    var ev = new MouseEvent('mousemove', {
      clientX: x, clientY: y, bubbles: true, cancelable: true, view: window
    });
    canvas.dispatchEvent(ev);
    document.dispatchEvent(new MouseEvent('mousemove', {
      clientX: x, clientY: y, bubbles: true, cancelable: true, view: window
    }));
  }

  function clickAt(x, y) {
    // Phaser consumes mouse events on the canvas and stops them from reaching
    // the game's own #content handlers, so fire by dispatching there instead.
    var host = document.getElementById('content') || canvas || TT.game().canvas;
    var opts = { clientX: x, clientY: y, button: 0,
                 buttons: 1, bubbles: true, cancelable: true, view: window };
    host.dispatchEvent(new MouseEvent('mousedown', opts));
    clearTimeout(releaseTimer);
    releaseTimer = setTimeout(function () {
      var opts2 = { clientX: x, clientY: y, button: 0,
                    buttons: 0, bubbles: true, cancelable: true, view: window };
      host.dispatchEvent(new MouseEvent('mouseup', opts2));
    }, 90);
  }

  /* ---------- observation + loop ---------- */
  var policy = new Policy();
  var lastRound = null, lastPid = null;

  function pickPid(assign) {
    for (var pid in assign) if (assign[pid] === 'mouse') return pid;
    return null;
  }

  function readAssignments() {
    var parts = (document.cookie || '').split(';');
    for (var i = 0; i < parts.length; i++) {
      var p = parts[i].trim();
      if (p.indexOf('inputSetAssignments=') !== 0) continue;
      try {
        var data = JSON.parse(decodeURIComponent(p.split('=').slice(1).join('=')));
        var map = {};
        var names = { mouse: 'mouse', arrowKeys: 'arrows', WASDKeys: 'qwasd' };
        for (var pid in data) map[String(pid)] = names[data[pid]] || null;
        return map;
      } catch (e) { return {}; }
    }
    return {};
  }

  function buildObs(snap, pid) {
    var me = null;
    for (var i = 0; i < snap.tanks.length; i++) if (snap.tanks[i].id === pid) me = snap.tanks[i];
    if (!me) return null;
    return {
      type: 'obs', tick: A.ticks, t: snap.t, round: snap.round,
      reset: snap.round !== lastRound,
      you: { id: pid, channel: 'mouse', canReverse: true, x: me.x, y: me.y,
             rot: me.rot, alive: me.alive, hp: me.hp },
      tanks: snap.tanks, projectiles: snap.projectiles,
      walls: snap.walls, map: snap.map, maze: snap.maze, scores: snap.scores,
      crates: snap.crates || []
    };
  }

  var A = window.__auto = {
    running: false, ticks: 0, shots: 0, pid: null, error: null,
    lastMs: 0, maxMs: 0, sumMs: 0,
    status: function () {
      return { running: this.running, pid: this.pid, round: lastRound,
               ticks: this.ticks, shots: this.shots, mode: policy.mode,
               nthreat: policy.dbgThreats,
               nwarn: policy.dbgWarns, selfblock: policy.selfBlock,
               surv: (policy.dbgPlanner && policy.dbgPlanner.survivable) | 0,
               lastMs: Math.round(this.lastMs * 10) / 10,
               avgMs: this.ticks ? Math.round(this.sumMs / this.ticks * 10) / 10 : 0,
               maxMs: Math.round(this.maxMs * 10) / 10,
               error: this.error };
    }
  };

  A.tick = function () {
    var _t0 = performance.now();
    try {
      var snap = TT.snapshot();
      if (!snap || snap.state !== 'in round' || !snap.tanks.length) return;
      if (!A.pid) {
        A.pid = pickPid(readAssignments());
        if (!A.pid) { A.error = 'no mouse player in inputSetAssignments'; return; }
        TT.channelPlayerIds.mouse = A.pid;
      }
      if (snap.round !== lastRound) {
        lastRound = snap.round;
        policy.reset();
        policy.planner.last = null;
      }
      var obs = buildObs(snap, A.pid);
      if (!obs) return;
      var act = policy.step(obs);
      var ops = TT.inputs('mouse', act);
      if (ops.cursor) moveMouse(ops.cursor[0], ops.cursor[1]);
      if (ops.click || act.fire) {
        A.shots++;
        if (ops.cursor) clickAt(ops.cursor[0], ops.cursor[1]);
        else if (lastCursor) clickAt(lastCursor[0], lastCursor[1]);
      }
      TT.setDebug({
        me: { x: obs.you.x, y: obs.you.y }, heading: act.heading,
        throttle: act.throttle, fire: !!act.fire, mode: policy.mode,
        nthreat: policy.dbgThreats, nwarn: policy.dbgWarns,
        selfblock: policy.selfBlock, shot: policy.dbgShot, tick: A.ticks,
        paths: policy.dbgPaths
      });
      A.ticks++;
    } catch (e) {
      A.error = String(e && e.stack || e);
      console.error('[auto]', e);
    }
    A.lastMs = performance.now() - _t0;
    A.sumMs += A.lastMs;
    if (A.lastMs > A.maxMs) A.maxMs = A.lastMs;
  };

  A.start = function () {
    if (A.running) return 'already running';
    A.running = true;
    TT.startTracking();
    TT.overlay(true);
    A.timer = setInterval(A.tick, 50);
    return 'started';
  };
  A.stop = function () {
    A.running = false;
    clearInterval(A.timer);
    TT.overlay(false);
    return 'stopped';
  };

  console.log('[auto] loaded; call __auto.start()');
  setTimeout(function () { try { A.start(); } catch (e) {} }, 1500);
})();
