const suiteNames = {logic: 'Game logic', route: 'Campaign', campaign: 'Campaign', motion: 'Character motion', motion_viewport: 'Rendered character motion'};
const stageNames = ['Opening', 'Checkpoint', 'Return route', 'Encounter approach', 'Encounter and finish'];
const sourceNames = {working: 'Working copy', installed_candidate: 'Reviewed candidate', published: 'Library build'};
const readable = value => String(value ?? '').replace(/[_/]+/g, ' ').trim();
function element(tag, text = '') {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}
function link(text, path) {
  const node = element('a', text);
  node.href = path;
  node.target = '_blank';
  node.rel = 'noopener';
  return node;
}
function reportLink(id) { return link('Raw report', '/api/device-checks/' + encodeURIComponent(id)); }
function originLabel(test) {
  const host = test.provenance?.execution_origin?.host;
  if (host === 'rg_ds_plus' || (!host && test.origin === 'handheld')) return 'RG DS Plus';
  if (host === 'local_studio') return 'Studio host';
  return test.origin || 'Execution host unrecorded';
}
function stageLabel(number) {
  return 'Stage ' + (Number(number) + 1) + (stageNames[number] ? ' · ' + stageNames[number] : '');
}
function sourceLabel(test) {
  const kind = sourceNames[test.source] || 'Source unrecorded';
  return kind + (test.source === 'published' ? ' · build ' : ' · based on build ') + test.version;
}
function renderCases(parent, rows) {
  if (!Array.isArray(rows) || !rows.length) return;
  const outcomes = {pass: 'passed', fail: 'failed', measurement: 'measured', unverified: 'unverified'};
  const counts = Object.entries(outcomes).map(([key, label]) => {
    const count = rows.filter(row => row.outcome === key).length;
    return count ? count + ' ' + label : '';
  }).filter(Boolean);
  parent.append(element('h5', 'Checks'), element('p', rows.length + ' reported · ' + counts.join(' · ')));
  const other = element('details');
  other.append(element('summary', 'Passed checks and measurements'));
  for (const row of rows) {
    const detail = element('details');
    const title = element('summary', readable(row.case) + ' · ' + (outcomes[row.outcome] || 'unknown outcome'));
    detail.append(title);
    for (const [key, value] of Object.entries(row.details || {})) {
      detail.append(element('p', readable(key) + ' — ' + (typeof value === 'object' ? JSON.stringify(value) : value)));
    }
    if (['pass', 'measurement'].includes(row.outcome)) other.append(detail);
    else parent.append(detail);
  }
  if (other.childElementCount > 1) parent.append(other);
}
function artifactType(item, report) {
  const name = item.original_name || item.name;
  const kind = report.artifact_sources?.[name];
  if (kind) return kind;
  if (report.suite === 'motion' && report.motion_evidence) {
    if (name === report.motion_evidence.live_viewport && report.mode === 'protected_viewport') return 'viewport_capture';
    if (['diagnostic-gait.gif', 'pose-contact-sheet.png', 'gait-cycle-strip.png'].includes(name)) return 'sprite_study';
  }
  return '';
}
function renderArtifacts(parent, test, report) {
  if (!test.evidence_id || !test.artifacts?.length) return;
  const files = element('div'), preview = element('figure');
  files.className = 'test-artifacts';
  preview.hidden = true;
  let selected;
  parent.append(element('h5', 'Saved evidence'), files, preview);
  for (const item of test.artifacts) {
    if (typeof item.name !== 'string' || !/^[\w.-]+$/.test(item.name) || item.name === '.' || item.name === '..') continue;
    const src = '/api/evidence/' + encodeURIComponent(test.evidence_id) + '/' + encodeURIComponent(item.name);
    const name = item.original_name || item.name, mime = item.mime_type || '';
    const kind = artifactType(item, report);
    const gif = mime === 'image/gif', image = /^image\/(png|jpeg|webp|gif)$/.test(mime);
    const video = /^video\/(mp4|webm|ogg|quicktime)$/.test(mime);
    if (!image && !video) { files.append(link(name, src)); continue; }
    let label = video ? 'Video' : gif ? 'Animation' : 'Image';
    if (kind === 'sprite_study') label = 'Sprite study';
    if (kind === 'viewport_capture') label = video || gif ? 'Gameplay clip' : 'Gameplay frame';
    if (kind === 'viewport_clip') label = 'Gameplay clip';
    const button = element('button', (gif ? 'Play ' : 'Open ') + label.toLowerCase() + ' · ' + name);
    button.type = 'button';
    button.setAttribute('aria-pressed', 'false');
    files.append(button);
    button.onclick = () => {
      preview.querySelector('video')?.pause();
      preview.replaceChildren();
      preview.hidden = true;
      if (selected) selected.setAttribute('aria-pressed', 'false');
      if (selected === button) { selected = null; return; }
      selected = button;
      button.setAttribute('aria-pressed', 'true');
      const media = element(video ? 'video' : 'img');
      if (video) { media.controls = true; media.preload = 'none'; media.playsInline = true; }
      else media.alt = label + ' · ' + name;
      const caption = element('figcaption', label + ' · ' + name + ' ');
      if (kind === 'sprite_study' && report.motion_evidence?.image_source === 'original_candidate_art') {
        caption.append('· sampled from the character artwork ');
      }
      caption.append(link('Open original', src));
      media.onerror = () => { if (media.parentNode === preview) media.replaceWith(element('p', 'This preview could not be displayed.')); };
      media.src = src;
      preview.append(media, caption);
      preview.hidden = false;
    };
  }
}
function renderCheck(parent, test) {
  const report = test.report || test.partial_report?.report || {};
  const suite = suiteNames[report.suite || test.suite] || report.suite || test.suite || 'Game test';
  parent.append(element('h4', suite), element('p', originLabel(test) + ' · ' + sourceLabel(test)));
  if (test.content_id) {
    const source = element('p', 'Source snapshot ');
    source.append(element('code', test.content_id));
    parent.append(source);
  }
  const mode = {headless: 'Simulation without a display', protected_viewport: 'Protected game viewport'}[report.mode] || report.mode;
  const verdict = report.state || (typeof report.passed === 'boolean' ? (report.passed ? 'passed' : 'failed') : '');
  parent.append(element('p', [readable(test.state), verdict && verdict !== test.state ? readable(verdict) : '', mode].filter(Boolean).join(' · ')));
  if (test.partial_report && !test.report) parent.append(element('p', 'In-progress report'));
  if (report.error || test.stop_code || !(test.report || test.partial_report)) parent.append(element('p', report.error || test.reason || 'No test report has been recorded.'));
  if (report.visual_review_required) parent.append(element('p', 'Visual review requested.'));
  if (report.stages?.length) {
    parent.append(element('h5', 'Campaign stages'));
    for (const stage of report.stages) {
      const result = [stage.passed === true ? 'passed' : stage.passed === false ? 'failed' : 'incomplete'];
      if (Number.isFinite(stage.opening_checks)) result.push(stage.opening_checks + ' opening checks');
      if (stage.encounter) result.push(stage.encounter.openings + ' Encounter openings');
      parent.append(element('p', stageLabel(stage.stage) + ' · ' + result.join(' · ')));
      for (const error of [...(stage.errors || []), stage.missing].filter(Boolean)) parent.append(element('p', error));
      const timing = stage.timing || {}, frames = stage.viewport_timing || {};
      const stats = [[timing.physics_ticks, 'physics ticks'], [timing.simulated_seconds, 's simulated'],
        [timing.wall_seconds, 's elapsed in scene'], [timing.process_wall_seconds, 's including startup'],
        [frames.observations, 'render intervals'], [frames.p95_ms, 'ms at the 95th percentile'], [frames.max_ms, 'ms longest interval']];
      const values = stats.filter(([n]) => Number.isFinite(n));
      if (values.length) {
        const timingDetails = element('details');
        timingDetails.append(element('summary', 'Timing'), element('p', values.map(([n, unit]) => Number(n.toFixed(2)) + ' ' + unit).join(' · ')));
        parent.append(timingDetails);
      }
    }
  }
  if (report.current_stage != null && !report.stages?.some(s => s.stage === report.current_stage)) {
    parent.append(element('p', stageLabel(report.current_stage) + ' · no result recorded'));
  }
  renderCases(parent, report.cases);
  renderArtifacts(parent, test, report);
  const raw = element('p');
  raw.append(reportLink(test.job_id));
  if (test.evidence_id) raw.append(' · ', link('Evidence record', '/api/evidence/' + encodeURIComponent(test.evidence_id)));
  parent.append(raw);
}

// Reports follow the selected build. Discard late responses after a change of game.
export function developmentTeam(request, draftId, requests) {
  const field = id => document.getElementById('team-' + id);
  const panel = field('panel'), form = field('form'), games = field('game');
  const roles = field('roles'), tasks = field('tasks'), report = field('report');
  const goal = field('goal'), role = field('role'), status = field('status');
  const checks = field('checks'), checkList = field('check-list');
  const detail = field('check-detail');
  let selectedTask = '', signature = '', generation = 0, loading = false;
  let checkSignature = '', checkRequest = 0;
  const finalStates = new Set(['completed', 'cancelled', 'failed', 'blocked', 'interrupted']);
  function reset() {
    generation++;
    selectedTask = signature = '';
    report.hidden = true;
    report.replaceChildren();
    tasks.replaceChildren();
    checks.hidden = true;
    checkList.replaceChildren();
    closeCheck();
    checkSignature = '';
    status.textContent = '';
  }
  function closeCheck() {
    checkRequest++;
    detail.querySelector('video')?.pause();
    detail.hidden = true;
    detail.replaceChildren();
  }
  async function showCheck(id) {
    const serial = ++checkRequest, start = generation;
    const body = element('div', 'Loading test report…');
    body.setAttribute('aria-busy', 'true');
    const close = element('button', 'Close report');
    close.type = 'button';
    close.onclick = () => {
      closeCheck();
      document.getElementById('inspect-' + id)?.focus();
    };
    detail.hidden = false;
    detail.querySelector('video')?.pause();
    detail.replaceChildren(close, body);
    close.focus();
    const reload = element('button', 'Refresh report');
    reload.type = 'button';
    reload.onclick = () => showCheck(id);
    try {
      const test = await request('device-checks/' + encodeURIComponent(id));
      if (serial !== checkRequest || start !== generation) return;
      if (test.job_id !== id || Number(test.version) !== Number(games.value)) throw new Error('The report belongs to another test.');
      body.replaceChildren();
      renderCheck(body, test);
      if (!finalStates.has(test.state)) body.append(reload);
    } catch (error) {
      if (serial !== checkRequest || start !== generation) return;
      reload.textContent = 'Retry';
      body.replaceChildren(element('p', error.message), reload, ' ', reportLink(id));
    } finally { body.removeAttribute('aria-busy'); }
  }
  function updateGames(builds, current) {
    const prior = games.value;
    const version = Number(games.value) || current;
    games.replaceChildren(...builds.map(b => new Option(b.game.title + ' · v' + b.version, b.version)));
    if (builds.some(b => b.version === version)) games.value = version;
    if (prior && games.value !== prior) reset();
  }
  async function showTask(id) {
    selectedTask = id;
    const start = generation;
    try {
      const task = await request('team/' + encodeURIComponent(id));
      if (start !== generation || selectedTask !== id) return;
      report.hidden = false;
      report.replaceChildren(element('h3', task.role + ' report'), element('p', task.goal),
        element('p', task.state + ' · ' + (task.activity || '')), element('p', task.result || ''));
      for (const note of task.observations || []) {
        const text = element('p', note.summary);
        if (note.evidence_id) {
          const id = note.evidence_id;
          const open = element('button', 'View capture');
          open.type = 'button';
          open.onclick = async () => {
            open.disabled = true;
            try {
              const receipt = await request('evidence/' + encodeURIComponent(id));
              const links = (receipt.artifacts || []).map(item => {
                const link = element('a', item.name);
                link.href = '/api/evidence/' + encodeURIComponent(id) + '/' + encodeURIComponent(item.name);
                link.target = '_blank';
                link.rel = 'noopener';
                return link;
              });
              const host = receipt.execution_origin?.host;
              open.replaceWith(element('small', host === 'rg_ds_plus' || receipt.origin === 'handheld' ? 'Captured on the handheld' :
                host === 'local_studio' ? 'Captured on a Studio host' : 'Capture host unrecorded'),
                ...links.flatMap(link => [' ', link]));
            } catch (error) { status.textContent = error.message; open.disabled = false; }
          };
          text.append(' ', open);
        }
        report.append(text);
      }
    } catch (error) { if (start === generation && id === selectedTask) status.textContent = error.message; }
  }
  async function refresh() {
    if (!panel.open || !games.value || loading) return;
    loading = true;
    const start = generation;
    try {
      const query = '?version=' + encodeURIComponent(games.value);
      const [data, results] = await Promise.all([request('team' + query), request('device-checks' + query)]);
      if (start !== generation) return;
      const next = JSON.stringify([data, results]);
      if (signature === next) return;
      signature = next;
      roles.replaceChildren(...data.roles.map(name => new Option(name)));
      const nextChecks = JSON.stringify(results.tests);
      if (nextChecks !== checkSignature) {
        checkSignature = nextChecks;
        checks.hidden = !results.tests.length;
        checkList.replaceChildren(...results.tests.map(test => {
          const item = document.createElement('li');
          const label = element('div', (suiteNames[test.suite] || test.suite || 'Game test') + ' · ' + readable(test.report_state || test.state));
          const date = new Date(test.created * 1000);
          const when = test.created && Number.isFinite(date.valueOf()) ? date.toLocaleString(undefined, {month:'short', day:'numeric', hour:'numeric', minute:'2-digit'}) : '';
          label.append(element('small', [sourceLabel(test), when].filter(Boolean).join(' · ')));
          const open = element('button', 'Inspect test');
          open.type = 'button';
          open.id = 'inspect-' + test.job_id;
          open.setAttribute('aria-controls', detail.id);
          open.onclick = () => showCheck(test.job_id);
          item.append(label, open);
          return item;
        }));
      }
      tasks.replaceChildren();
      status.textContent = data.tasks.length ? '' : 'No tasks for this build yet.';
      for (const task of data.tasks) {
        const item = document.createElement('li');
        const label = element('div', task.role + ' · ' + task.goal);
        label.append(element('small', task.state + ' · ' + (task.activity || '')));
        item.append(label);
        const read = element('button', 'Read report');
        read.onclick = () => showTask(task.id);
        item.append(read);
        if (!finalStates.has(task.state)) {
          const stop = element('button', 'Stop task');
          stop.onclick = async () => {
            stop.disabled = true;
            try { await request('team', {action: 'cancel', id: task.id}); await refresh(); }
            catch (error) { status.textContent = error.message; stop.disabled = false; }
          };
          item.append(stop);
        }
        tasks.append(item);
      }
      if (selectedTask) await showTask(selectedTask);
    } catch (error) { if (start === generation) status.textContent = error.message; }
    finally { loading = false; if (start !== generation) void refresh(); }
  }
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('button'), start = generation;
    const body = {action: 'launch', version: Number(games.value), role: role.value.trim(), goal: goal.value.trim()};
    button.disabled = true;
    try {
      await request('team', {...body, id: draftId(form, body)});
      requests.delete(form);
      if (generation === start && goal.value.trim() === body.goal) goal.value = '';
      await refresh();
    } catch (error) { status.textContent = error.message; }
    finally { button.disabled = false; }
  };
  games.onchange = () => { reset(); void refresh(); };
  panel.ontoggle = () => { if (panel.open) void refresh(); else closeCheck(); };
  return {updateGames, refresh};
}
