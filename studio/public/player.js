const frame = document.getElementById('playfield');
const status = document.getElementById('status');
const controls = new URLSearchParams(location.search);
const managed = controls.has('input');
const keySet = new Set(['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Enter', 'Escape', 'Space', 'r']);
const pressed = new Set();
let sendMap, streetRoute;

function handoff(key, down) {
  if (!keySet.has(key) || typeof down !== 'boolean' || pressed.has(key) === down) return;
  if (down) pressed.add(key);
  else pressed.delete(key);
  frame.contentWindow.postMessage({type: 'key', key, down}, '*');
}

function clearKeys() {
  for (const key of pressed) handoff(key, false);
}

window.addEventListener('message', event => {
  if (event.source !== frame.contentWindow) return;
  if (event.data?.type === 'ready') {
    status.hidden = true;
    frame.focus();
    if (streetRoute) frame.contentWindow.postMessage(streetRoute, '*');
  } else if (event.data?.type === 'game-error') {
    status.hidden = false;
    status.textContent = 'This game stopped. Return to the studio to try another build.';
    clearKeys();
  } else if (event.data?.type === 'game-map') {
    sendMap?.(event.data.state);
  }
});

if (managed) {
  const port = Number(controls.get('input'));
  const token = controls.get('ticket');
  if (Number.isInteger(port) && port > 1024 && port <= 65535 && /^[a-f0-9]{32}$/.test(token || '')) {
    const endpoint = `http://127.0.0.1:${port}/${token}`;
    const channel = new EventSource(endpoint);
    let queuedMap, sendingMap = false, mapTimer;
    let lastMap = -Infinity;
    async function flushMap() {
      mapTimer = undefined;
      if (!queuedMap || sendingMap) return;
      const delay = 175 - (performance.now() - lastMap);
      if (delay > 0) {
        mapTimer = setTimeout(flushMap, delay);
        return;
      }
      sendingMap = true;
      lastMap = performance.now();
      const state = queuedMap;
      queuedMap = undefined;
      try {
        const result = await fetch(endpoint + '/map', {
          method: 'POST', body: JSON.stringify(state), credentials: 'omit', keepalive: true
        });
        if (result.status >= 500) queuedMap ??= state;
      } catch {
        queuedMap ??= state;
      } finally {
        sendingMap = false;
        if (queuedMap) mapTimer = setTimeout(flushMap, 175);
      }
    }
    sendMap = state => {
      if (!Array.isArray(state) || state.length !== 7 || !state.every(Number.isFinite)) return;
      queuedMap = state;
      if (!sendingMap && mapTimer === undefined) flushMap();
    };
    channel.onmessage = event => {
      const message = JSON.parse(event.data);
      if (message.type === 'game-route') {
        streetRoute = message;
        if (status.hidden) frame.contentWindow.postMessage(streetRoute, '*');
      } else {
        handoff(message.key, message.down);
      }
    };
    channel.onerror = clearKeys;
    window.addEventListener('pagehide', () => channel.close(), {once: true});
  }
} else {
  for (const [event, down] of [['keydown', true], ['keyup', false]]) {
    window.addEventListener(event, input => {
      const key = input.key === ' ' ? 'Space' : input.key;
      if (!keySet.has(key)) return;
      input.preventDefault();
      handoff(key, down);
    });
  }
  window.addEventListener('blur', clearKeys);
}
