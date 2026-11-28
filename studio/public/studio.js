import {arcade} from './game.js';
import {developmentTeam} from './team.js';

const $ = id => document.getElementById(id);
const notice = $('notice');
const chat = $('chat');
const idea = $('idea');
const versions = $('versions');
const scripted = $('scripted-game');
const voiceStatus = $('voice-status');
const readAloud = $('read-aloud');
let state, selected, recorder, recordingTimer, audioBusy, activeMic;
let voiceIntent;
let newest = 0;
try { newest = Number(localStorage.getItem('pocket-release') || 0); } catch {}
const seenTurns = new Set();
let chatSignature, boardSignature, releaseSignature;
let pollInProgress = false;
let mutationInProgress = 0;
const requests = new WeakMap();

function announce(message) {
  notice.textContent = message;
  notice.hidden = false;
}
async function request(path, data, mime = 'application/json') {
  const response = await fetch('/api/' + path, data === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': mime}, body: mime === 'application/json' ? JSON.stringify(data) : data,
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}
const team = developmentTeam(request, draftId, requests);

function message(text, kind) {
  const p = document.createElement('p');
  p.className = 'message ' + kind;
  p.textContent = text;
  chat.append(p);
}
function speak(text) {
  if (!readAloud.checked || !window.speechSynthesis || audioBusy || recorder) return;
  speechSynthesis.speak(new SpeechSynthesisUtterance(text));
}

const game = arcade($('game'), $('hud'), (won, score) => {
  $('cover').hidden = false;
  $('tagline').textContent = won ? 'You did it! Want to go again?' : `You collected ${score}. Give it another go!`;
  $('play').textContent = '▶ Play again';
  $('play').focus();
});
function showBuild(version) {
  const build = state.builds.find(item => item.version === version);
  if (!build) return;
  selected = version;
  versions.value = version;
  scripted.hidden = true;
  scripted.removeAttribute('src');
  scripted.parentElement.dataset.format = build.game.format || 'legacy';
  $('game').hidden = ['canvas', 'native'].includes(build.game.format);
  if (['canvas', 'native'].includes(build.game.format)) game.stop();
  else game.setGame(build.game);
  $('cover').hidden = false;
  $('hero').textContent = build.game.hero || '✦';
  $('game-title').textContent = build.game.title;
  $('tagline').textContent = build.game.tagline;
  $('play').textContent = '▶ Play';
}
function tab(name) {
  $('studio').hidden = name !== 'studio';
  $('ideas').hidden = name !== 'ideas';
  $('studio-tab').setAttribute('aria-pressed', name === 'studio');
  $('ideas-tab').setAttribute('aria-pressed', name === 'ideas');
  if (name === 'ideas') team.refresh();
  if (name === 'ideas' && $('cover').hidden) showBuild(selected);
}
$('studio-tab').onclick = () => tab('studio');
$('ideas-tab').onclick = () => tab('ideas');
versions.onchange = () => showBuild(Number(versions.value));
$('play').onclick = async () => {
  if (state.builds.find(build => build.version === selected)?.game.format === 'native') {
    try {
      await request('play-session', {action: 'start', version: selected});
      announce('Opening this native build on the handheld. Its screens and playtest evidence are available through the studio.');
    } catch (error) { announce(error.message); }
    return;
  }
  $('cover').hidden = true;
  if (state.builds.find(build => build.version === selected)?.game.format === 'canvas') {
    scripted.src = '/canvas/' + selected;
    scripted.hidden = false;
    scripted.focus();
  } else game.start();
};
window.addEventListener('message', event => {
  if (event.source === scripted.contentWindow && event.data?.type === 'game-error') {
    announce('This game stopped. Pick a build to try again.');
    showBuild(selected);
  }
});

function row(list, title, detail, action, handler) {
  const line = document.createElement('li');
  const copy = document.createElement('div');
  copy.textContent = title;
  const caption = document.createElement('small');
  caption.textContent = detail;
  copy.append(caption);
  line.append(copy);
  if (action) {
    const button = document.createElement('button');
    button.textContent = action;
    button.onclick = () => act(button, handler);
    line.append(button);
  }
  list.append(line);
  return line;
}

function render(data) {
  const latest = data.builds[0];
  state = data;
  $('setup-status').hidden = Boolean(state.capabilities?.maker_configured);
  $('send-idea').disabled = !state.capabilities?.maker_configured;
  for (const id of ['mic', 'feedback-mic']) {
    $(id).disabled = !state.capabilities?.voice;
    $(id).title = state.capabilities?.voice ? 'Record your idea' : 'Voice is not configured. Type your idea below.';
  }
  const releases = data.builds.map(build => build.version).join(',');
  if (releases !== releaseSignature) {
    releaseSignature = releases;
    versions.replaceChildren(...data.builds.map(build => new Option(
      `v${build.version}${build.version === latest.version ? ' · newest' : ''}`, build.version,
    )));
    if (selected && !data.builds.some(build => build.version === selected)) showBuild(latest.version);
    else if (selected) versions.value = selected;
    else showBuild(latest.version);
    if (newest && latest.version > newest) announce(`Build v${latest.version} is ready! Pick it from the Build menu to play.`);
    team.updateGames(data.builds, selected);
    newest = latest.version;
    try { localStorage.setItem('pocket-release', String(newest)); } catch {}
  }
  const conversation = JSON.stringify(data.turns);
  if (conversation !== chatSignature) {
    chat.replaceChildren();
    message(data.welcome, 'agent');
    for (const turn of data.turns) {
      message(turn.text, 'player');
      if (turn.reply) {
        message(turn.reply, 'agent');
        if (turn.build_version) {
          const open = document.createElement('button');
          open.textContent = 'Try build ' + turn.build_version;
          open.onclick = () => showBuild(turn.build_version);
          chat.append(open);
        }
        if (turn.status === 'done' && chatSignature && !seenTurns.has(turn.id)) speak(turn.reply);
        if (turn.status === 'done') seenTurns.add(turn.id);
      } else if (!turn.activity?.length) {
        message(turn.status === 'queued' ? 'Idea sent · Up next' : turn.status === 'waiting' ? 'Work is queued · I’ll continue when it finishes' : 'Reading your request…', 'agent');
      }
      if (turn.activity?.length) {
        const activity = document.createElement('details');
        activity.open = ['working', 'waiting'].includes(turn.status);
        const summary = document.createElement('summary');
        summary.textContent = activity.open ? turn.activity.at(-1) : 'Activity';
        const steps = document.createElement('ol');
        for (const step of turn.activity) {
          const line = document.createElement('li');
          line.textContent = step;
          steps.append(line);
        }
        activity.append(summary, steps);
        chat.append(activity);
      }
    }
    chatSignature = conversation;
    chat.scrollTop = chat.scrollHeight;
  }
  const board = JSON.stringify([data.feedback, data.builds, data.native_jobs]);
  if (board !== boardSignature) {
    boardSignature = board;
    const notes = data.feedback.filter(item => item.status !== 'superseded');
    const open = notes.filter(item => !['released', 'needs detail'].includes(item.status)).length;
    $('idea-count').textContent = open || '';
    $('backlog').replaceChildren();
    if (!notes.length) row($('backlog'), 'Your playtest ideas go here.', 'Play a build and save something you’d like to change.');
    for (const item of notes) {
      const detail = item.released ? `Released in v${item.released} · played on v${item.version}`
        : `${item.next && item.status === 'queued' ? 'Next up' : item.status} · v${item.version}${item.error ? ' · ' + item.error : ''}`;
      const action = item.status === 'failed' ? 'Retry' : item.status === 'queued' && !item.next ? 'Build next' : null;
      const progress = item.status === 'working' && item.activity?.length ? ' · ' + item.activity.at(-1) : '';
      row($('backlog'), item.text, detail + progress, action,
          () => request(item.status === 'failed' ? 'retry' : 'priority', {id: item.id}));
    }
    $('history').replaceChildren();
    $('native-jobs').replaceChildren();
    for (const job of (data.native_jobs || []).slice(-8).reverse()) {
      const build = data.builds.find(item => item.game.project_id === job.project_id);
      row($('native-jobs'), build?.game.title || 'Native project', job.message || job.reason || job.state);
    }
    const shown = new Set();
    for (const build of data.builds) {
      const line = row($('history'), `v${build.version} · ${build.game.title}`, build.note, 'Try this build', () => {
        tab('studio');
        showBuild(build.version);
        $('play').focus();
      });
      if (!shown.has(build.lineage) && build.game.format === 'native') {
        const button = document.createElement('button');
        button.textContent = 'Export source history';
        button.onclick = () => act(button, async () => {
          const file = await request('project', {action: 'export_git', version: build.version});
          const link = document.createElement('a');
          link.href = file.download_url;
          link.download = 'pocket-game-studio-source-history.git-stream.gz';
          link.textContent = 'Download Git history';
          button.replaceWith(link);
          link.focus();
        });
        line.append(button);
      }
      shown.add(build.lineage);
    }
  }
  if (!$('ideas').hidden) team.refresh();
  if (!$('auto').disabled) $('auto').checked = data.auto;
}

async function refresh() {
  if (pollInProgress) return;
  pollInProgress = true;
  try {
    const data = await request('state');
    if (!mutationInProgress) render(data);
  } catch (error) {
    announce('Could not reach Pocket Game Studio. Reconnecting…');
  } finally {
    pollInProgress = false;
  }
}
async function act(button, action) {
  if (button.disabled) return;
  button.disabled = true;
  mutationInProgress++;
  try { await action(); }
  catch (error) { announce(error.message || 'Please try again.'); }
  finally {
    button.disabled = false;
    mutationInProgress--;
    await refresh();
  }
}
function draftId(form, payload) {
  const signature = JSON.stringify(payload);
  const old = requests.get(form);
  if (old?.signature === signature) return old.id;
  const id = crypto.randomUUID();
  requests.set(form, {signature, id});
  return id;
}
function submit(form, field, button, path, payload) {
  const text = field.value.trim();
  if (!text) return field.focus();
  const body = {text, ...payload};
  const other = [...form.querySelectorAll('button:not([type=button])')].filter(control => control !== button);
  if (button.disabled) return;
  other.forEach(control => { control.disabled = true; });
  return act(button, async () => {
    const receipt = await request(path, {...body, id: draftId(form, body)});
    if (field.value.trim() === text) field.value = '';
    requests.delete(form);
    if (receipt.kind === 'build') announce('Build queued.');
    else if (receipt.kind === 'feedback') announce(`Idea saved for build v${body.version}.`);
  }).finally(() => other.forEach(control => { control.disabled = false; }));
}
$('composer').onsubmit = event => {
  event.preventDefault();
  if (voiceIntent && event.submitter)
    submit(event.target, idea, event.submitter, 'turn', {intent: voiceIntent, version: selected});
};
$('feedback-form').onsubmit = event => {
  event.preventDefault();
  if (selected && event.submitter)
    submit(event.target, $('feedback'), event.submitter, 'feedback', {version: selected});
};
$('auto').onchange = event => act(event.target, () => request('auto', {enabled: event.target.checked}));

readAloud.onchange = () => { if (!readAloud.checked) window.speechSynthesis?.cancel(); };

for (const button of document.querySelectorAll('[data-voice-intent]')) {
  button.onclick = () => {
    if (audioBusy) return;
    voiceIntent = voiceIntent === button.dataset.voiceIntent ? undefined : button.dataset.voiceIntent;
    for (const item of document.querySelectorAll('[data-voice-intent]'))
      item.setAttribute('aria-pressed', item.dataset.voiceIntent === voiceIntent);
    $('mic').hidden = $('send-idea').hidden = !voiceIntent;
    voiceStatus.textContent = !voiceIntent ? 'Choose what you want to do.'
      : voiceIntent === 'build' ? 'Tell me what you want to play.' : 'What should we dream up together?';
  };
}
$('feedback-mode').onclick = () => {
  $('feedback-mic').hidden = false;
  $('feedback-mode').hidden = true;
  $('feedback-voice').textContent = 'Tell me what to change in the build you chose.';
};

function wireMicrophone(button, field, status, prepare) {
  const title = button.title;
  button.onclick = async () => {
    if (activeMic === button && recorder?.state === 'recording') return recorder.stop();
    if (audioBusy) return;
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
      status.textContent = 'Microphone unavailable here. You can type your idea.';
      return;
    }
    let stream;
    const sendVoice = prepare();
    audioBusy = true;
    activeMic = button;
    window.speechSynthesis?.cancel();
    try {
      stream = await navigator.mediaDevices.getUserMedia({audio: true});
      recorder = new MediaRecorder(stream);
      const parts = [];
      recorder.ondataavailable = event => parts.push(event.data);
      recorder.onstop = async () => {
        clearTimeout(recordingTimer);
        stream.getTracks().forEach(track => track.stop());
        button.setAttribute('aria-pressed', false);
        button.title = title;
        status.textContent = 'Turning your voice into text…';
        try {
          const mime = recorder.mimeType.split(';')[0];
          const response = await request('voice', new Blob(parts, {type: mime}), mime);
          if (response.text) {
            field.value = response.text.slice(0, 1200);
            status.textContent = 'Sending your words…';
            await sendVoice();
            status.textContent = field.value ? 'Your words are here. Tap Send to try again.' : 'Sent.';
          } else status.textContent = 'I couldn’t hear any words. Try again or type.';
        } catch (error) {
          status.textContent = error.message;
        } finally {
          recorder = null;
          audioBusy = false;
        }
      };
      recorder.start();
      button.setAttribute('aria-pressed', true);
      button.title = 'Stop recording';
      status.textContent = 'Recording · tap Stop when ready';
      recordingTimer = setTimeout(() => { if (recorder?.state === 'recording') recorder.stop(); }, 25000);
    } catch {
      stream?.getTracks().forEach(track => track.stop());
      recorder = null;
      audioBusy = false;
      status.textContent = 'Allow microphone access or type your idea.';
    }
  };
}
wireMicrophone($('mic'), idea, voiceStatus, () => {
  const intent = voiceIntent;
  const version = selected;
  return () => submit($('composer'), idea, $('send-idea'), 'turn', {intent, version});
});
wireMicrophone($('feedback-mic'), $('feedback'), $('feedback-voice'), () => {
  const version = selected;
  return () => submit($('feedback-form'), $('feedback'), $('save-feedback'), 'feedback', {version});
});

refresh();
setInterval(refresh, 1800);
