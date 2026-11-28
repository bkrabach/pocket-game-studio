// Boot the same isolated canvas used by the player and return its observed screen.
const {spawn} = require('node:child_process');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const {setTimeout: delay} = require('node:timers/promises');

async function until(action, message, timeout = 6500) {
    const end = Date.now() + timeout;
    while (Date.now() < end) {
        const value = await action().catch(() => null);
        if (value) return value;
        await delay(90);
    }
    throw Error(message);
}

async function main() {
    const [url, keys] = process.argv.slice(2);
    const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'pocket-qa-'));
    const options = ['--headless', '--disable-gpu', '--disable-dev-shm-usage', '--disable-background-networking',
                     '--mute-audio', '--no-first-run', '--disable-extensions', '--disable-breakpad', '--remote-debugging-port=0', '--window-size=640,480',
                     '--user-data-dir=' + profile, 'about:blank'];
    if (process.platform === 'linux') options.unshift('--no-sandbox', '--ozone-platform=headless', '--no-zygote', '--single-process');
    const env = {...process.env, XDG_CONFIG_HOME: path.join(profile, 'config'),
                 XDG_CACHE_HOME: path.join(profile, 'cache')};
    const ownGroup = process.env.POCKET_MANAGED_PLAYTEST !== '1';
    const chrome = spawn(process.env.POCKET_CHROMIUM || '/usr/bin/chromium', options,
                         {env, detached: ownGroup, stdio: ['ignore', 'ignore', 'pipe']});
    let startupError = '';
    chrome.stderr.on('data', data => { startupError = (startupError + data).slice(-1200); });
    chrome.on('error', error => { startupError = error.message; });
    let socket;
    try {
        const portFile = path.join(profile, 'DevToolsActivePort');
        let port;
        try {
            port = (await until(() => fs.readFile(portFile, 'utf8'), 'Chromium did not start.', 14000)).split('\n')[0];
        } catch (error) {
            if (startupError) throw Error(error.message + ' ' + startupError.trim().split('\n').at(-1));
            throw error;
        }
        const targets = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
        socket = new WebSocket(targets.find(target => target.type === 'page').webSocketDebuggerUrl);
        const pending = new Map();
        let sequence = 0;
        socket.addEventListener('message', event => {
            const message = JSON.parse(event.data);
            pending.get(message.id)?.(message);
            pending.delete(message.id);
        });
        await until(async () => socket.readyState === WebSocket.OPEN, 'Could not connect to the playtest page.');
        const call = (method, params = {}) => new Promise((resolve, reject) => {
            const id = ++sequence;
            const timeout = setTimeout(() => {
                pending.delete(id);
                reject(Error('Chromium stopped responding.'));
            }, 5500);
            pending.set(id, message => {
                clearTimeout(timeout);
                if (message.error) reject(Error(message.error.message));
                else resolve(message.result);
            });
            socket.send(JSON.stringify({id, method, params}));
        });
        await call('Emulation.setDeviceMetricsOverride', {width: 640, height: 480, mobile: false, deviceScaleFactor: 1});
        await call('Page.navigate', {url});
        const state = () => call('Runtime.evaluate', {expression: 'document.querySelector("canvas")?.dataset.state'})
            .then(result => result.result.value);
        if (await until(state, 'The game did not draw a ready screen.') !== 'ready') {
            throw Error('The game worker stopped or did not signal ready.');
        }
        for (const key of JSON.parse(keys)) {
            const mapping = {ArrowUp: 38, ArrowDown: 40, ArrowLeft: 37, ArrowRight: 39, Enter: 13,
                             Escape: 27, Space: 32, r: 82};
            const params = {key: key === 'Space' ? ' ' : key, windowsVirtualKeyCode: mapping[key]};
            await call('Input.dispatchKeyEvent', {...params, type: 'rawKeyDown'});
            await delay(70);
            await call('Input.dispatchKeyEvent', {...params, type: 'keyUp'});
        }
        await delay(180);
        if (await state() !== 'ready') throw Error('The game worker stopped after input.');
        const screenshot = await call('Page.captureScreenshot', {format: 'png'});
        const preview = await call('Page.captureScreenshot', {format: 'jpeg', quality: 68})
            .catch(() => null);
        process.stdout.write(JSON.stringify({screenshot: screenshot.data, preview: preview?.data}));
    } finally {
        socket?.close();
        if (chrome.pid) {
            if (chrome.exitCode === null && chrome.signalCode === null) {
                const closed = new Promise(resolve => chrome.once('exit', resolve));
                chrome.kill();
                await Promise.race([closed, delay(500)]);
            }
            try { if (ownGroup) process.kill(-chrome.pid, 'SIGKILL'); else chrome.kill('SIGKILL'); }
            catch (error) { if (error.code !== 'ESRCH') throw error; }
        }
        chrome.stderr.destroy();
        await fs.rm(profile, {recursive: true, force: true, maxRetries: 5});
    }
}

main().catch(error => { process.stderr.write(error.message); process.exitCode = 1; });
