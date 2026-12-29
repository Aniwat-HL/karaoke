'use strict';
const $ = id => document.getElementById(id);
const clock = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
const sleep = ms => new Promise(r => setTimeout(r, ms));

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function api(path, options = {}) {
  if (options.body) options = { ...options, body: JSON.stringify(options.body), headers: { 'Content-Type': 'application/json' } };
  let res;
  try { res = await fetch(path, options); }
  catch { throw new Error('ติดต่อโปรแกรมไม่ได้ เปิด start.bat อยู่หรือไม่'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `ผิดพลาด (${res.status})`);
  return data;
}

/* ---------- home: search and library ---------- */

function songButton(song, note) {
  const button = el('button', 'song');
  const img = el('img');
  img.src = `https://i.ytimg.com/vi/${song.id}/mqdefault.jpg`;
  img.alt = '';
  img.loading = 'lazy';
  const info = el('span', 'info');
  const sub = el('span', 'sub', [song.channel, clock(song.duration), note].filter(Boolean).join(' · '));
  info.append(el('span', 'name', song.title), sub);
  button.append(img, info);
  button.addEventListener('click', () => openSong(song));
  return button;
}

function queueButton(song) {
  const button = el('button', '', '+ คิว');
  button.setAttribute('aria-label', 'เก็บเข้าคิว ' + song.title);
  button.addEventListener('click', () => addToQueue(song));
  return button;
}

const prefetch = song => { fetch(`/api/songs/${song.id}/prefetch`, { method: 'POST' }).catch(() => {}); };

$('searchForm').addEventListener('submit', async e => {
  e.preventDefault();
  const q = $('query').value.trim();
  if (!q) return;
  const submit = $('searchForm').querySelector('button');
  submit.disabled = true;
  $('homeMessage').textContent = 'กำลังค้นหา…';
  try {
    const rows = await api('/api/search?q=' + encodeURIComponent(q));
    $('results').replaceChildren(...rows.map(resultRow));
    $('resultsSection').hidden = false;
    $('homeMessage').textContent = rows.length ? '' : 'ไม่พบเพลง ลองใช้คำอื่น';
    if (rows.length && !rows[0].ready) prefetch(rows[0]);
  } catch (err) { $('homeMessage').textContent = err.message; }
  submit.disabled = false;
});

function resultRow(song) {
  const li = el('li');
  const button = songButton(song, song.ready ? 'พร้อมร้อง' : '');
  if (!song.ready) {
    // Resting on a song is a strong hint: start its slow YouTube step before the click.
    let timer;
    button.addEventListener('pointerenter', () => { timer = setTimeout(prefetch, 300, song); });
    button.addEventListener('pointerleave', () => clearTimeout(timer));
  }
  li.append(button, queueButton(song));
  return li;
}

async function loadLibrary() {
  try {
    const songs = await api('/api/songs');
    $('libraryEmpty').hidden = songs.length > 0;
    $('library').replaceChildren(...songs.map(song => {
      const li = el('li');
      const del = el('button', '', 'ลบ');
      del.setAttribute('aria-label', 'ลบ ' + song.title);
      del.addEventListener('click', async () => {
        if (!confirm(`ลบ "${song.title}" ออกจากเครื่อง?`)) return;
        try {
          if (queue.some(s => s.id === song.id)) await saveQueue(queue.filter(s => s.id !== song.id));
          await api('/api/songs/' + song.id, { method: 'DELETE' });
        } catch (err) { $('homeMessage').textContent = err.message; }
        loadLibrary();
      });
      li.append(songButton(song, song.hasLyrics ? '' : 'ยังไม่มีเนื้อเพลง'), queueButton(song), del);
      return li;
    }));
  } catch (err) { $('homeMessage').textContent = err.message; }
}

/* ---------- queue: prepared in the background, in this order ---------- */

let queue = [], dragId = null, queueSaving = 0;

const STEPS = { queued: 'รอเตรียม', download: 'กำลังโหลด', separate: 'กำลังตัดเสียงร้อง', save: 'กำลังบันทึก', done: 'พร้อมร้อง' };

async function saveQueue(items) {
  queue = items;
  drawQueue();
  queueSaving++;
  try {
    const saved = await api('/api/queue', {
      method: 'PUT',
      body: items.map(({ id, title, channel, duration }) => ({ id, title, channel, duration })),
    });
    if (queueSaving === 1) { queue = saved; drawQueue(); }
  } catch (err) { $('homeMessage').textContent = err.message; }
  queueSaving--;
}

function addToQueue(song) {
  if (queue.some(s => s.id === song.id)) { $('homeMessage').textContent = 'เพลงนี้อยู่ในคิวแล้ว'; return; }
  $('homeMessage').textContent = '';
  saveQueue([...queue, { ...song, state: 'queued', progress: 0 }]);
}

function moveInQueue(id, to) {
  const from = queue.findIndex(s => s.id === id);
  if (from < 0 || to < 0 || to >= queue.length || from === to) return;
  const items = [...queue];
  items.splice(to, 0, ...items.splice(from, 1));
  saveQueue(items);
}

function queueStatus(song) {
  if (song.state === 'error') return `ไม่สำเร็จ: ${song.error}`;
  const percent = ['download', 'separate'].includes(song.state) ? Math.round(song.progress * 100) : 0;
  return STEPS[song.state] + (percent ? ` ${percent}%` : '');
}

function drawQueue() {
  $('next').hidden = !queue.length;
  $('next').textContent = 'ถัดไป: ' + (queue[0]?.title ?? '');
  $('queueEmpty').hidden = queue.length > 0;
  $('queueStart').hidden = !queue.length;
  if (dragId) return;  // rebuilding the rows would cancel the drag
  const rows = [...$('queue').children];
  if (rows.length === queue.length && rows.every((r, i) => r.dataset.id === queue[i].id)) {
    rows.forEach((row, i) => paintStatus(row, queue[i]));  // same order: keep focus and hover
    return;
  }
  const focused = document.activeElement?.closest?.('#queue li') && document.activeElement;
  const focusKey = focused && [focused.closest('li').dataset.id, focused.dataset.act];
  $('queue').replaceChildren(...queue.map(queueRow));
  if (focusKey) {
    const row = [...$('queue').children].find(r => r.dataset.id === focusKey[0]);
    const same = row?.querySelector(`[data-act="${focusKey[1]}"]`);
    (same?.disabled ? row.querySelector('[data-act]:not(:disabled)') : same)?.focus();
  }
}

function paintStatus(row, song) {
  const sub = row.querySelector('.sub');
  sub.textContent = queueStatus(song);
  sub.classList.toggle('error', song.state === 'error');
  sub.classList.toggle('ready', song.state === 'done');
}

function queueRow(song, index) {
  const li = el('li');
  li.dataset.id = song.id;
  li.draggable = true;
  const act = (name, text, label, run, disabled) => {
    const b = el('button', 'small', text);
    b.dataset.act = name;
    b.disabled = !!disabled;
    b.setAttribute('aria-label', `${label} ${song.title}`);
    b.title = label;
    b.addEventListener('click', run);
    return b;
  };
  const at = () => queue.findIndex(s => s.id === song.id);
  const sing = act('sing', '', 'ร้องเลย', () => startFromQueue(song));
  sing.className = 'qsong';
  sing.append(el('span', 'name', song.title), el('span', 'sub'));
  li.append(
    el('span', 'grip', '⠿'), sing,
    act('up', '↑', 'เลื่อนขึ้น', () => moveInQueue(song.id, at() - 1), index === 0),
    act('down', '↓', 'เลื่อนลง', () => moveInQueue(song.id, at() + 1), index === queue.length - 1),
    act('drop', '✕', 'เอาออกจากคิว', () => saveQueue(queue.filter(s => s.id !== song.id))),
  );
  paintStatus(li, song);
  li.addEventListener('dragstart', e => {
    dragId = song.id;
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/plain', song.title);
    li.classList.add('dragging');
  });
  li.addEventListener('dragend', () => { dragId = null; li.classList.remove('dragging'); drawQueue(); });
  return li;
}

$('queue').addEventListener('dragover', e => {
  if (!dragId) return;
  e.preventDefault();
  const dragged = $('queue').querySelector('.dragging');
  const over = e.target.closest('#queue li');
  if (!dragged || !over || over === dragged) return;
  const box = over.getBoundingClientRect();
  over[e.clientY < box.top + box.height / 2 ? 'before' : 'after'](dragged);
});
$('queue').addEventListener('drop', e => {
  if (!dragId) return;
  e.preventDefault();
  const order = [...$('queue').children].map(r => r.dataset.id);
  dragId = null;
  $('queue').querySelector('.dragging')?.classList.remove('dragging');
  const items = order.map(id => queue.find(s => s.id === id)).filter(Boolean);
  $('queue').replaceChildren();  // buttons at the ends change, so rebuild
  saveQueue(items);
});

function startFromQueue(song) {
  openSong(song);
  saveQueue(queue.filter(s => s.id !== song.id));
}
$('queueStart').addEventListener('click', () => { if (queue.length) startFromQueue(queue[0]); });
$('next').addEventListener('click', () => { if (queue.length && !tap) startFromQueue(queue[0]); });

async function pollQueue() {
  for (;;) {
    if (!queueSaving && !dragId && queue.some(s => !['done', 'error'].includes(s.state))) {
      try {
        const fresh = await api('/api/queue');
        if (!queueSaving && !dragId) {
          const finished = fresh.some(s => s.state === 'done' && queue.some(o => o.id === s.id && o.state !== 'done'));
          queue = fresh;
          drawQueue();
          if (finished && !song) loadLibrary();
        }
      } catch { /* the server is restarting; try again */ }
    }
    await sleep(1000);
  }
}

/* ---------- audio: both stems run on one clock, so they cannot drift ----------
   A song is a list of chunks. A finished song is one chunk; a song still being
   separated grows chunk by chunk while it plays. */

const RATE = 44100;  // same as the server's audio, so chunks join without resampling
let ctx, musicGain, vocalGain;
let chunks = [], songLength = 0, sources = [];
let playing = false, waiting = false, startedAt = 0, position = 0;

function initAudio() {
  if (ctx) return;
  ctx = new AudioContext({ latencyHint: 'interactive', sampleRate: RATE });
  musicGain = ctx.createGain();
  vocalGain = ctx.createGain();
  musicGain.connect(ctx.destination);
  vocalGain.connect(ctx.destination);
  musicGain.gain.value = +$('musicVol').value;
  vocalGain.gain.value = +$('vocalVol').value;
}

const duration = () => songLength;
const buffered = () => chunks.length ? chunks[chunks.length - 1].end : 0;
const complete = () => songLength > 0 && buffered() >= songLength - 0.001;
const currentTime = () => playing ? Math.min(Math.max(position, position + ctx.currentTime - startedAt), buffered()) : position;
const onGrid = t => Math.round(t * RATE) / RATE;

function stopSources() {
  for (const s of sources) { s.onended = null; s.stop(); }
  sources = [];
}

function schedule(chunk) {
  if (chunk.end <= position) return;
  const skip = Math.max(position - chunk.start, 0);
  const at = startedAt + Math.max(chunk.start - position, 0);
  chunk.stems.forEach((buffer, i) => {
    const s = ctx.createBufferSource();
    s.buffer = buffer;
    s.connect(i ? vocalGain : musicGain);
    s.start(at, skip);
    if (!i) s.onended = () => {
      if (chunk.end < buffered()) return;
      if (complete()) songEnded(); else stall();
    };
    sources.push(s);
  });
}

function addChunk(stems, start) {
  const chunk = { stems, start, end: start + stems[0].duration };
  chunks.push(chunk);
  if (playing) schedule(chunk);
  else if (waiting && (buffered() > position + 1 || complete())) play();
}

function setPlayLabel() { $('play').textContent = playing || waiting ? 'หยุด' : 'เล่น'; }

function play(from = position) {
  if (!songLength) return;
  ctx.resume();
  stopSources();
  playing = false;
  if (from >= duration() - 0.05) from = 0;
  position = onGrid(from);
  if (position >= buffered() - 0.05) return stall();
  if (waiting) say('');
  waiting = false;
  playing = true;
  startedAt = onGrid(ctx.currentTime + 0.05);
  chunks.forEach(schedule);
  setPlayLabel();
}

// Playback reached audio that is not separated yet: continue by itself once it is.
function stall() {
  position = currentTime();
  stopSources();
  playing = false;
  waiting = true;
  say('กำลังตัดเสียงช่วงนี้…');
  setPlayLabel();
}

function pause() {
  position = currentTime();
  playing = waiting = false;
  stopSources();
  setPlayLabel();
}

function seek(to) {
  to = Math.min(Math.max(to, 0), duration());
  if (playing || waiting) play(to); else position = to;
}

async function songEnded() {
  pause();
  position = duration();
  if (tap) return finishTap();
  if (!queue.length) return;
  const token = openToken;
  say(`เพลงถัดไป: ${queue[0].title}`);
  await sleep(4000);
  if (token !== openToken) return;
  say('');
  // Replaying or opening a dialog in the meantime means the singer is not done here.
  if (!playing && position >= duration() && !$('lyricsDialog').open && !tap && queue.length) startFromQueue(queue[0]);
}

/* ---------- video: muted, and steered to follow the audio clock ---------- */

const video = $('video');

async function loadVideo(id, token) {
  const path = `/api/songs/${id}/video`;
  try {
    let job = await api(path, { method: 'POST' });
    while (job.state === 'download') {
      if (token !== openToken) return;
      $('videoStatus').textContent = `กำลังโหลดวิดีโอ ${Math.round(job.progress * 100)}%`;
      await sleep(700);
      job = await api(path);
    }
    if (token !== openToken) return;
    if (job.state !== 'done') throw new Error(job.error);
    $('videoStatus').textContent = '';
    video.src = `/media/${id}/video.mp4`;
    video.hidden = false;
  } catch {
    if (token === openToken) $('videoStatus').textContent = 'โหลดวิดีโอไม่ได้ ใช้ภาพนิ่งแทน';
  }
}

function clearVideo() {
  video.pause();
  video.removeAttribute('src');
  video.load();
  video.hidden = true;
  $('videoStatus').textContent = '';
}

function syncVideo(time) {
  if (video.hidden || video.readyState < 1 || video.seeking) return;
  const target = Math.min(Math.max(time, 0), video.duration || 0);
  const drift = video.currentTime - target;
  // Small drift is absorbed by speed, so the picture never visibly jumps.
  if (Math.abs(drift) > (playing ? 0.35 : 0.05)) video.currentTime = target;
  else video.playbackRate = playing && Math.abs(drift) > 0.03 ? 1 - drift * 0.5 : 1;
  const run = playing && target < video.duration - 0.05;
  if (run && video.paused) video.play().catch(() => {});
  if (!run && !video.paused) video.pause();
}

/* ---------- microphone ---------- */

let mic = null, micBusy = false;

async function toggleMic() {
  if (micBusy) return;
  if (mic) {
    mic.stream.getTracks().forEach(t => t.stop());
    mic.nodes.forEach(n => n.disconnect());
    mic = null;
  } else {
    micBusy = true;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
      });
      const input = ctx.createMediaStreamSource(stream);
      const level = ctx.createGain(), delay = ctx.createDelay(1), feedback = ctx.createGain(), wet = ctx.createGain();
      delay.delayTime.value = 0.19;
      input.connect(level);
      level.connect(ctx.destination);
      level.connect(delay);
      delay.connect(feedback).connect(delay);
      delay.connect(wet).connect(ctx.destination);
      mic = { stream, level, feedback, wet, nodes: [input, level, delay, feedback, wet] };
      setMicLevels();
    } catch { say('เปิดไมค์ไม่ได้ ตรวจสอบว่าอนุญาตให้เว็บนี้ใช้ไมค์แล้ว', 5000); }
    micBusy = false;
  }
  $('mic').textContent = mic ? 'ปิดไมค์' : 'เปิดไมค์';
  $('mic').setAttribute('aria-pressed', String(!!mic));
  if (mic) say('ใช้หูฟังเพื่อกันเสียงหอน', 3500);
}

function setMicLevels() {
  if (!mic) return;
  mic.level.gain.value = +$('micVol').value;
  mic.wet.gain.value = +$('echo').value;
  mic.feedback.gain.value = +$('echo').value * 0.8;
}

/* ---------- lyrics ---------- */

function parseLrc(text) {
  const stamped = [];
  for (const raw of text.split(/\r?\n/)) {
    const stamps = [...raw.matchAll(/\[(\d+):(\d+(?:[.:]\d+)?)\]/g)];
    const words = raw.replace(/\[[^\]]*\]|<\d+:[\d.]+>/g, '').trim();
    for (const m of stamps) stamped.push({ start: +m[1] * 60 + parseFloat(m[2].replace(':', '.')), text: words });
  }
  stamped.sort((a, b) => a.start - b.start);
  // A blank stamped line marks where the previous line stops.
  return stamped.map((line, i) => ({
    ...line, end: Math.min(stamped[i + 1]?.start ?? Infinity, line.start + 10),
  })).filter(line => line.text);
}

const stripStamps = text => text.split(/\r?\n/).map(l => l.replace(/\[[^\]]*\]/g, '').trim()).filter(Boolean);

let song = null, lines = [], openToken = 0;
const slots = [...document.querySelectorAll('.line')].map(line => ({
  line, text: line.querySelector('.text'), base: line.querySelector('.base'), fill: line.querySelector('.fill'), shown: null,
}));

function showLyrics() {
  lines = parseLrc(song.lyrics);
  const untimed = !lines.length && song.lyrics.trim();
  $('plain').hidden = !untimed;
  $('plain').textContent = untimed ? song.lyrics : '';
  $('lines').hidden = !lines.length;
  $('offset').textContent = `${song.offset > 0 ? '+' : ''}${song.offset.toFixed(1)} วิ`;
  say(song.lyrics.trim() ? '' : 'ยังไม่มีเนื้อเพลง กด “เนื้อเพลง” ด้านบนเพื่อค้นหาหรือวางเอง');
}

function setSlot(slot, line) {
  if (slot.shown === line) return;
  slot.shown = line;
  slot.base.textContent = slot.fill.textContent = line ? line.text : '';
  slot.fill.style.clipPath = 'inset(0 100% 0 0)';
  fitSlot(slot);
}

function fitSlot(slot) {
  slot.text.style.fontSize = '';
  const room = slot.line.clientWidth, need = slot.text.offsetWidth;
  if (room && need > room) slot.text.style.fontSize = (room / need * 0.98) + 'em';
}
addEventListener('resize', () => slots.forEach(fitSlot));

function drawLyrics(time) {
  let current = -1;
  while (current + 1 < lines.length && lines[current + 1].start <= time) current++;
  // Current and next line alternate between the top and bottom row.
  const shown = Math.max(current, 0);
  for (const n of [shown, shown + 1]) setSlot(slots[n % 2], lines[n] || null);
  for (const slot of slots) {
    if (!slot.shown) continue;
    const { start, end } = slot.shown;
    const done = Math.min(Math.max((time - start) / (end - start || 1), 0), 1);
    slot.fill.style.clipPath = `inset(0 ${(1 - done) * 100}% 0 0)`;
  }
  // Count in after a long instrumental gap.
  const next = lines[current + 1];
  const gap = next ? next.start - (current < 0 ? 0 : lines[current].end) : 0;
  const wait = next ? next.start - time : 0;
  $('countdown').textContent = gap > 3 && wait > 0 && wait <= 3 ? '●'.repeat(Math.ceil(wait)) : '';
}

let sayTimer;
function say(text, forMs) {
  clearTimeout(sayTimer);
  $('notice').textContent = text;
  if (forMs) sayTimer = setTimeout(() => { $('notice').textContent = ''; }, forMs);
}

let dragging = false;
function frame() {
  if (song) {
    const t = currentTime();
    if (!dragging) $('seek').value = t;
    $('now').textContent = clock(dragging ? +$('seek').value : t);
    const heard = t - (playing ? ctx.outputLatency || 0 : 0);
    syncVideo(heard);
    if (lines.length && !tap) drawLyrics(heard - song.offset);
  }
  requestAnimationFrame(frame);
}

/* ---------- tap-to-time ---------- */

let tap = null;

function startTap(textLines) {
  tap = { lines: textLines, times: [] };
  $('tapPanel').hidden = false;
  $('lines').hidden = $('plain').hidden = true;
  say('');
  drawTap();
  play(0);
}

function drawTap() {
  const n = tap.times.length;
  $('tapNext').textContent = tap.lines[n] ?? '';
  $('tapAfter').textContent = tap.lines[n + 1] ?? '';
  $('tapUndo').disabled = n === 0;
}

function markTap() {
  if (!playing) return play();
  tap.times.push(Math.max(currentTime() - (ctx.outputLatency || 0), 0));
  if (tap.times.length === tap.lines.length) finishTap(); else drawTap();
}

function undoTap() {
  if (!tap.times.length) return;
  const at = tap.times.pop();
  seek(Math.max(at - 3, 0));
  drawTap();
}

function endTap() {
  tap = null;
  $('tapPanel').hidden = true;
  showLyrics();
}

async function finishTap() {
  const { lines: words, times } = tap;
  if (!times.length) return endTap();
  const stamp = s => `[${String(Math.floor(s / 60)).padStart(2, '0')}:${(s % 60).toFixed(2).padStart(5, '0')}]`;
  // Lines never reached (the song ended first) are kept at the very end so no text is lost.
  const lrc = words.map((w, i) => stamp(times[i] ?? duration()) + w).join('\n');
  endTap();
  try { await saveLyrics({ lyrics: lrc, offset: 0 }); say('บันทึกจังหวะแล้ว', 3000); }
  catch (err) { say(err.message); }
}

/* ---------- lyrics dialog ---------- */

async function saveLyrics(change) {
  const id = song.id;
  const saved = await api(`/api/songs/${id}/lyrics`, { method: 'PUT', body: change });
  if (song?.id === id) { song = saved; showLyrics(); }
}

$('editLyrics').addEventListener('click', () => {
  if (tap) return;
  $('lyricsText').value = song.lyrics;
  $('lyricsQuery').value = song.title;
  $('lyricsResults').replaceChildren();
  $('lyricsMessage').textContent = '';
  $('lyricsDialog').showModal();
});
$('lyricsClose').addEventListener('click', () => $('lyricsDialog').close());

$('lyricsSearch').addEventListener('submit', async e => {
  e.preventDefault();
  const q = $('lyricsQuery').value.trim();
  if (!q) return;
  $('lyricsMessage').textContent = 'กำลังค้นหา…';
  try {
    const rows = await api('/api/lyrics?q=' + encodeURIComponent(q));
    $('lyricsMessage').textContent = rows.length
      ? `เพลงนี้ยาว ${clock(song.duration)} เลือกเนื้อที่ความยาวใกล้กัน`
      : 'ไม่พบเนื้อเพลง ลองพิมพ์แค่ชื่อเพลง หรือวางเนื้อเอง';
    $('lyricsResults').replaceChildren(...rows.map(row => {
      const li = el('li');
      const pick = el('button', '', `${row.title} · ${row.artist} · ${clock(row.duration)} · ${row.synced ? 'มีจังหวะ' : 'ไม่มีจังหวะ'}`);
      pick.addEventListener('click', () => { $('lyricsText').value = row.text; $('lyricsMessage').textContent = 'กดบันทึกเพื่อใช้เนื้อนี้'; });
      li.append(pick);
      return li;
    }));
  } catch (err) { $('lyricsMessage').textContent = err.message; }
});

$('lyricsSave').addEventListener('click', async () => {
  try { await saveLyrics({ lyrics: $('lyricsText').value, offset: 0 }); $('lyricsDialog').close(); }
  catch (err) { $('lyricsMessage').textContent = err.message; }
});

$('lyricsTap').addEventListener('click', () => {
  const words = stripStamps($('lyricsText').value);
  if (!words.length) { $('lyricsMessage').textContent = 'วางเนื้อเพลงก่อน แล้วค่อยจับจังหวะ'; return; }
  if (!complete()) { $('lyricsMessage').textContent = 'รอโหลดเพลงให้เสร็จก่อน'; return; }
  $('lyricsDialog').close();
  startTap(words);
});

async function nudge(by) {
  if (!song) return;
  song.offset = Math.round((song.offset + by) * 10) / 10;
  $('offset').textContent = `${song.offset > 0 ? '+' : ''}${song.offset.toFixed(1)} วิ`;
  try { await api(`/api/songs/${song.id}/lyrics`, { method: 'PUT', body: { offset: song.offset } }); }
  catch (err) { say(err.message, 4000); }
}

/* ---------- open and close the player ---------- */

async function openSong(info) {
  initAudio();
  ctx.resume();
  const token = ++openToken;
  if (tap) endTap();
  pause();
  song = { lyrics: '', offset: 0, ...info };
  position = songLength = 0;
  chunks = [];
  $('home').hidden = true;
  $('player').hidden = false;
  $('play').disabled = true;
  $('editLyrics').disabled = true;
  $('nowPlaying').textContent = song.title;
  $('backdrop').style.backgroundImage = `url(https://i.ytimg.com/vi/${song.id}/hqdefault.jpg)`;
  $('total').textContent = clock(song.duration);
  slots.forEach(s => setSlot(s, null));
  clearVideo();
  showLyrics();
  say('กำลังเตรียมเพลง…');
  try {
    const job = await api('/api/songs/' + song.id, { method: 'POST' });
    if (token !== openToken) return;
    loadVideo(song.id, token);
    if (job.state === 'done') await openFinished(job.song, token);
    else await openLive(info.id, token);
  } catch (err) {
    if (token === openToken) { waiting = false; setPlayLabel(); say(err.message); }
  }
}

function songReady(length) {
  songLength = length;
  $('seek').max = length;
  $('total').textContent = clock(length);
  $('play').disabled = false;
}

function takeMeta(meta) {
  song = meta;
  $('editLyrics').disabled = false;
  $('nowPlaying').textContent = song.title;
  showLyrics();
}

async function openFinished(meta, token) {
  takeMeta(meta);
  say('กำลังเปิดเพลง…');
  const stems = await Promise.all(['instrumental', 'vocals'].map(async stem => {
    const res = await fetch(`/media/${meta.id}/${stem}.m4a`);
    if (!res.ok) throw new Error('โหลดไฟล์เสียงไม่ได้');
    return ctx.decodeAudioData(await res.arrayBuffer());
  }));
  if (token !== openToken) return;
  songReady(stems[0].duration);
  addChunk(stems, 0);
  showLyrics();
  play(0);
}

// The song is being separated right now: play each stretch as it arrives.
async function openLive(id, token) {
  let got = 0, total = 0, haveMeta = false;
  while (!total || got < total) {
    const job = await api('/api/songs/' + id);
    if (token !== openToken) return;
    if (job.state === 'error') throw new Error(job.error);
    if (!haveMeta && job.song && job.lyricsDone) {
      haveMeta = true;
      const busy = $('notice').textContent;
      takeMeta(job.song);
      if (!playing) say(busy);
    }
    if (!total && job.total) {
      total = job.total;
      songReady(total / RATE);
      play(0);
    }
    if (!total && job.state === 'done') return openFinished(job.song, token);
    if (job.ready > got) {
      const res = await fetch(`/api/songs/${id}/live?start=${got}`);
      if (token !== openToken) return;
      if (!res.ok) return openFinished(job.song, token);
      const pcm = new Int16Array(await res.arrayBuffer());
      if (token !== openToken) return;
      const n = pcm.length / 4;
      const stems = [0, 2].map(first => {
        const buffer = ctx.createBuffer(2, n, RATE);
        for (const side of [0, 1]) {
          const out = buffer.getChannelData(side);
          for (let i = 0, j = first + side; i < n; i++, j += 4) out[i] = pcm[j] / 32768;
        }
        return buffer;
      });
      addChunk(stems, got / RATE);
      got += n;
    } else {
      if (!total) say(job.state === 'download' ? 'กำลังโหลดเพลงจาก YouTube…' : 'กำลังตัดเสียงร้อง…');
      await sleep(100);
    }
  }
  // Lyrics can arrive after the sound.
  while (!haveMeta) {
    const job = await api('/api/songs/' + id);
    if (token !== openToken) return;
    if (job.state === 'error') throw new Error(job.error);
    if (job.lyricsDone) { haveMeta = true; takeMeta(job.song); } else await sleep(300);
  }
}

function closeSong() {
  openToken++;
  if (tap) endTap();
  pause();
  if (mic) toggleMic();
  clearVideo();
  if (document.fullscreenElement) document.exitFullscreen();
  song = null;
  chunks = [];
  songLength = 0;
  lines = [];
  $('player').hidden = true;
  $('home').hidden = false;
  loadLibrary();
}

const togglePlay = () => {
  if (waiting) { pause(); say(''); } else if (playing) pause(); else play();
};

$('back').addEventListener('click', closeSong);
$('play').addEventListener('click', togglePlay);
$('seek').addEventListener('input', () => { dragging = true; });
$('seek').addEventListener('change', () => { dragging = false; seek(+$('seek').value); });
$('musicVol').addEventListener('input', e => { musicGain.gain.value = +e.target.value; });
$('vocalVol').addEventListener('input', e => { vocalGain.gain.value = +e.target.value; });
$('mic').addEventListener('click', toggleMic);
$('micVol').addEventListener('input', setMicLevels);
$('echo').addEventListener('input', setMicLevels);
$('earlier').addEventListener('click', () => nudge(-0.2));
$('later').addEventListener('click', () => nudge(0.2));
$('tapMark').addEventListener('click', markTap);
$('tapUndo').addEventListener('click', undoTap);
$('tapCancel').addEventListener('click', () => { pause(); endTap(); });
$('fullscreen').addEventListener('click', () => {
  if (document.fullscreenElement) document.exitFullscreen(); else $('player').requestFullscreen();
});
// Inside the desktop program the window itself has to go fullscreen as well.
document.addEventListener('fullscreenchange', () => {
  window.pywebview?.api?.set_fullscreen(!!document.fullscreenElement);
});
let idleTimer;
$('player').addEventListener('pointermove', () => {
  $('player').classList.remove('idle');
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => $('player').classList.add('idle'), 2500);
});

addEventListener('keydown', e => {
  if (!song || $('lyricsDialog').open || e.ctrlKey || e.altKey || e.metaKey) return;
  if (e.code === 'Space') {
    e.preventDefault();
    if (e.repeat) return;
    // Drop focus so the browser does not also "click" the focused button on key-up.
    document.activeElement?.blur();
    if (tap) markTap(); else togglePlay();
  } else if (e.target.type !== 'range' && !tap) {
    if (e.code === 'ArrowLeft') seek(currentTime() - 5);
    if (e.code === 'ArrowRight') seek(currentTime() + 5);
  }
});

/* ---------- settings and updates ---------- */

$('openSettings').addEventListener('click', async () => {
  try {
    const s = await api('/api/settings');
    $('folderPath').value = s.songsDir;
    $('folderPick').hidden = !window.pywebview?.api;
    $('folderMessage').textContent = s.warning;
    $('settingsMessage').textContent = '';
    $('versionText').textContent = `เวอร์ชัน ${s.version} · ตัวโหลด YouTube ${s.downloader}`;
    $('settingsDialog').showModal();
    if (s.move.state === 'moving') watchMove();
  } catch (err) { $('homeMessage').textContent = err.message; }
});
$('settingsClose').addEventListener('click', () => $('settingsDialog').close());

$('folderPick').addEventListener('click', async () => {
  const chosen = await window.pywebview.api.pick_folder();
  if (chosen) $('folderPath').value = chosen;
});
$('folderOpen').addEventListener('click', () => api('/api/settings/open-folder', { method: 'POST' })
  .catch(err => { $('folderMessage').textContent = err.message; }));

$('folderMove').addEventListener('click', async () => {
  $('folderMessage').textContent = '';
  try {
    await api('/api/settings/folder', { method: 'POST', body: { path: $('folderPath').value } });
    await watchMove();
  } catch (err) { $('folderMessage').textContent = err.message; }
});

async function watchMove() {
  $('folderMove').disabled = true;
  try {
    for (;;) {
      const { move, songsDir } = await api('/api/settings');
      if (move.state === 'error') { $('folderMessage').textContent = move.error; break; }
      if (move.state === 'done') {
        $('folderPath').value = songsDir;
        $('folderMessage').textContent = `ย้ายแล้ว ${move.count} เพลง ตอนนี้เก็บที่ ${songsDir}`;
        loadLibrary();
        break;
      }
      $('folderMessage').textContent = `กำลังย้าย ${Math.round(move.progress * 100)}%`;
      await sleep(400);
    }
  } finally { $('folderMove').disabled = false; }
}

$('downloaderUpdate').addEventListener('click', async e => {
  e.target.disabled = true;
  $('settingsMessage').textContent = 'กำลังอัปเดตตัวโหลด…';
  try { $('settingsMessage').textContent = (await api('/api/settings/downloader', { method: 'POST' })).message; }
  catch (err) { $('settingsMessage').textContent = err.message; }
  e.target.disabled = false;
});

function showUpdate(u) {
  const busy = u.state === 'download' || u.state === 'install';
  $('updateBar').hidden = !u.available;
  $('updateNow').hidden = busy;
  $('updateText').textContent = u.state === 'install' ? 'กำลังติดตั้ง โปรแกรมจะปิดแล้วเปิดใหม่เอง'
    : u.state === 'download' ? `กำลังโหลดอัปเดต ${Math.round(u.progress * 100)}%`
    : u.error || `มีเวอร์ชันใหม่ ${u.latest}`;
  return busy;
}

$('updateCheck').addEventListener('click', async () => {
  $('settingsMessage').textContent = 'กำลังตรวจ…';
  try {
    const u = await api('/api/update/check', { method: 'POST' });
    showUpdate(u);
    $('settingsMessage').textContent = !u.configured ? 'ยังไม่ได้ผูกกับ GitHub จึงยังตรวจหาอัปเดตไม่ได้'
      : u.error || (u.available ? `มีเวอร์ชันใหม่ ${u.latest} ปิดหน้านี้แล้วกด “อัปเดตเลย”` : 'เป็นเวอร์ชันล่าสุดแล้ว');
  } catch (err) { $('settingsMessage').textContent = err.message; }
});

$('updateNow').addEventListener('click', async () => {
  try {
    await api('/api/update/install', { method: 'POST' });
    do await sleep(400); while (showUpdate(await api('/api/update')));
  } catch { /* the program is closing to install the update */ }
});

// The check runs when the program starts; pick up its answer.
(async () => {
  for (let i = 0; i < 10; i++) {
    await sleep(1500);
    const u = await api('/api/update').catch(() => null);
    if (u && u.state !== 'checking') { if (u.available) showUpdate(u); return; }
  }
})();

loadLibrary();
api('/api/queue').then(items => { queue = items; drawQueue(); }).catch(() => {}).finally(pollQueue);
requestAnimationFrame(frame);
