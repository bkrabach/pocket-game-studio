const palettes = {
  space: ['#15182e', '#253258', '#a68ee9', '#47375a'],
  forest: ['#102f29', '#235041', '#b3dd86', '#28564b'],
  ocean: ['#102a41', '#145b76', '#6ce1e1', '#2c6f92'],
  candy: ['#432341', '#73355e', '#ffabd7', '#7e477d'],
  desert: ['#3b251b', '#825238', '#ffcc83', '#754136'],
};

export function arcade(canvas, hud, onEnd) {
  const ctx = canvas.getContext('2d');
  const {width, height} = canvas;
  const keys = new Set();
  let game, run, frame, target, previous;
  const margin = 22;
  const random = (range, offset) => offset + Math.random() * range;
  const point = () => ({x: random(width - 2 * margin, margin), y: random(height - 80, 54)});
  const close = (a, b, radius) => Math.hypot(a.x - b.x, a.y - b.y) < radius;

  function drawBackdrop() {
    const [dark, middle, light, ridge] = palettes[game.palette];
    const sky = ctx.createLinearGradient(0, 0, 0, height);
    sky.addColorStop(0, dark);
    sky.addColorStop(1, middle);
    ctx.fillStyle = sky;
    ctx.fillRect(0, 0, width, height);
    for (let i = 0; i < 72; i++) {
      ctx.globalAlpha = .15 + (i % 5) * .12;
      ctx.fillStyle = light;
      const x = (i * 163 + 31) % width;
      const y = (i * 97 + 19) % height;
      ctx.fillRect(x, y, i % 11 === 0 ? 3 : 1.3, i % 11 === 0 ? 3 : 1.3);
    }
    ctx.globalAlpha = .32;
    ctx.fillStyle = ridge;
    ctx.beginPath();
    ctx.moveTo(0, height - 42);
    for (let x = 0; x <= width; x += 20) {
      ctx.lineTo(x, Math.round((height - 44 + Math.sin(x / 38) * 12 + Math.cos(x / 72) * 9) / 5) * 5);
    }
    ctx.lineTo(width, height);
    ctx.lineTo(0, height);
    ctx.fill();
    ctx.globalAlpha = 1;
  }

  function drawIcon(symbol, entity, size) {
    ctx.font = size + 'px "Apple Color Emoji","Noto Color Emoji", sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = '#fff';
    ctx.fillText(symbol, entity.x, entity.y, size * 1.5);
  }

  function setGame(next) {
    stop();
    game = next;
    drawBackdrop();
  }

  function start() {
    stop();
    const player = {x: width / 2, y: height / 2};
    run = {
      player, prizes: [], enemies: [], score: 0, hearts: 3, elapsed: 0,
      invincible: 0, powered: 0,
      powerup: game.power === 'none' ? null : point(),
    };
    for (let i = 0; i < Math.min(game.goal, 5); i++) run.prizes.push(point());
    for (let i = 0; i < game.hazards; i++) {
      let spot = point();
      while (close(spot, player, 75)) spot = point();
      const angle = Math.random() * Math.PI * 2;
      run.enemies.push({...spot, dx: Math.cos(angle), dy: Math.sin(angle), angle});
    }
    hud.hidden = false;
    canvas.focus();
    previous = performance.now();
    frame = requestAnimationFrame(tick);
  }

  function stop() {
    cancelAnimationFrame(frame);
    run = null;
    hud.hidden = true;
    target = null;
    keys.clear();
  }

  function tick(now) {
    if (!run) return;
    const dt = Math.min((now - previous) / 1000, .05);
    previous = now;
    run.elapsed += dt;
    const {player} = run;
    const pad = Array.from(navigator.getGamepads?.() ?? []).find(Boolean);
    let dx = Number(keys.has('ArrowRight') || !!pad?.buttons[15]?.pressed) -
             Number(keys.has('ArrowLeft') || !!pad?.buttons[14]?.pressed);
    let dy = Number(keys.has('ArrowDown') || !!pad?.buttons[13]?.pressed) -
             Number(keys.has('ArrowUp') || !!pad?.buttons[12]?.pressed);
    if (pad) {
      if (Math.abs(pad.axes[0]) > .18) dx = pad.axes[0];
      if (Math.abs(pad.axes[1]) > .18) dy = pad.axes[1];
    }
    if (target) {
      dx = (target.x - player.x) / 18;
      dy = (target.y - player.y) / 18;
    }
    const length = Math.max(1, Math.hypot(dx, dy));
    player.x = Math.max(margin, Math.min(width - margin, player.x + dx * 185 * dt / length));
    player.y = Math.max(44, Math.min(height - margin, player.y + dy * 185 * dt / length));
    for (let i = 0; i < run.prizes.length; i++) {
      if (close(player, run.prizes[i], 23)) {
        run.score++;
        run.prizes[i] = point();
      }
    }
    if (run.powerup && close(player, run.powerup, 23)) {
      run.powerup = null;
      run.powered = run.elapsed + 6;
    }
    const powered = run.elapsed < run.powered;
    for (const enemy of run.enemies) {
      if (game.motion === 'chase') {
        const distance = Math.max(1, Math.hypot(player.x - enemy.x, player.y - enemy.y));
        enemy.dx = (player.x - enemy.x) / distance;
        enemy.dy = (player.y - enemy.y) / distance;
      } else if (game.motion === 'wander') {
        enemy.angle += (Math.random() - .5) * 10 * dt;
        enemy.dx = .7 * enemy.dx + .3 * Math.cos(enemy.angle);
        enemy.dy = .7 * enemy.dy + .3 * Math.sin(enemy.angle);
      }
      const speed = (23 + game.speed * 15) * (powered && game.power === 'slow' ? .38 : 1);
      enemy.x += enemy.dx * speed * dt;
      enemy.y += enemy.dy * speed * dt;
      if (enemy.x < margin || enemy.x > width - margin) {
        enemy.dx *= -1;
        enemy.angle = Math.PI - enemy.angle;
        enemy.x = Math.max(margin, Math.min(width - margin, enemy.x));
      }
      if (enemy.y < 44 || enemy.y > height - margin) {
        enemy.dy *= -1;
        enemy.angle *= -1;
        enemy.y = Math.max(44, Math.min(height - margin, enemy.y));
      }
      if (close(player, enemy, 23) && run.elapsed >= run.invincible && !(powered && game.power === 'shield')) {
        run.hearts--;
        run.invincible = run.elapsed + 1.4;
      }
    }
    const remaining = Math.max(0, Math.ceil(game.seconds - run.elapsed));
    const won = run.score >= game.goal;
    if (won || !remaining || run.hearts < 1) {
      const score = run.score;
      stop();
      drawBackdrop();
      onEnd(won, score);
      return;
    }
    drawBackdrop();
    for (const prize of run.prizes) drawIcon(game.prize, prize, 23);
    if (run.powerup) drawIcon(game.power === 'shield' ? '🛡️' : '⏳', run.powerup, 23);
    for (const enemy of run.enemies) drawIcon(game.hazard, enemy, 27);
    if (powered) {
      ctx.strokeStyle = '#d9fa78';
      ctx.beginPath();
      ctx.arc(player.x, player.y, 19, 0, Math.PI * 2);
      ctx.stroke();
    }
    if (run.elapsed >= run.invincible || Math.floor(run.elapsed * 13) % 2)
      drawIcon(game.hero, player, 30);
    const indicator = `${game.prize} ${run.score}/${game.goal}   ${'♥'.repeat(run.hearts)}   ${remaining}s`;
    if (hud.textContent !== indicator) hud.textContent = indicator;
    frame = requestAnimationFrame(tick);
  }

  function aim(event) {
    const rect = canvas.getBoundingClientRect();
    target = {x: (event.clientX - rect.left) * width / rect.width,
              y: (event.clientY - rect.top) * height / rect.height};
  }
  canvas.addEventListener('pointerdown', event => {
    if (!run) return;
    canvas.setPointerCapture(event.pointerId);
    aim(event);
  });
  canvas.addEventListener('pointermove', event => {
    if (canvas.hasPointerCapture(event.pointerId)) aim(event);
  });
  for (const event of ['pointerup', 'pointercancel', 'lostpointercapture'])
    canvas.addEventListener(event, () => { target = null; });
  canvas.addEventListener('keydown', event => {
    if (!run || !event.key.startsWith('Arrow')) return;
    event.preventDefault();
    keys.add(event.key);
  });
  canvas.addEventListener('keyup', event => keys.delete(event.key));
  canvas.addEventListener('blur', () => keys.clear());
  return {setGame, start, stop};
}
