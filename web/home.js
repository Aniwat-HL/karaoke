'use strict';
/* Everything outside the player: menu, lists, favourites, playlists and history. Loaded after app.js. */

const SVG = 'http://www.w3.org/2000/svg';
function icon(name) {
  const svg = document.createElementNS(SVG, 'svg'), use = document.createElementNS(SVG, 'use');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', '#i-' + name);
  svg.append(use);
  return svg;
}
function iconButton(name, label, run, className = 'round') {
  const b = el('button', className);
  b.title = label;
  b.setAttribute('aria-label', label);
  b.append(icon(name));
  b.addEventListener('click', run);
  return b;
}
const tell = text => { $('homeMessage').textContent = text; };
const slim = ({ id, title, channel, duration }) => ({ id, title, channel: channel || '', duration: duration || 0 });
const prefetch = song => { fetch(`/api/songs/${song.id}/prefetch`, { method: 'POST' }).catch(() => {}); };

/* ---------- saved lists ---------- */

let saved = null;  // null until loaded, so a failed load can never overwrite the file
let saveChain = Promise.resolve();

function store() {
  if (!saved) return;
  const body = structuredClone(saved);
  saveChain = saveChain.then(() => api('/api/collections', { method: 'PUT', body })).catch(err => tell(err.message));
}
const isFavorite = id => !!saved?.favorites.some(s => s.id === id);

function toggleFavorite(song) {
  if (!saved) return;
  saved.favorites = isFavorite(song.id) ? saved.favorites.filter(s => s.id !== song.id) : [slim(song), ...saved.favorites];
  store();
  for (const b of document.querySelectorAll(`.heart[data-id="${song.id}"]`)) paintHeart(b);
  if (view.name === 'favorites') show('favorites');
}
function paintHeart(b) {
  const on = isFavorite(b.dataset.id);
  b.setAttribute('aria-pressed', String(on));
  b.title = on ? 'เอาออกจากเพลงโปรด' : 'เพิ่มในเพลงโปรด';
}
function remember(song) {
  if (!saved) return;
  saved.history = [slim(song), ...saved.history.filter(s => s.id !== song.id)].slice(0, 200);
  store();
}

/* ---------- song rows ---------- */

function songRow(song, { note = '', extra = [] } = {}) {
  const li = el('li', 'songRow');
  const open = el('button', 'song');
  const img = el('img');
  img.src = `https://i.ytimg.com/vi/${song.id}/mqdefault.jpg`;
  img.alt = '';
  img.loading = 'lazy';
  const info = el('span', 'info');
  info.append(el('span', 'name', song.title),
    el('span', 'sub', [song.channel, song.duration ? clock(song.duration) : '', note || (song.ready ? 'พร้อมร้อง' : '')].filter(Boolean).join(' · ')));
  open.append(img, info);
  open.addEventListener('click', () => openSong(slim(song)));
  const heart = iconButton('heart', '', () => toggleFavorite(song), 'round heart');
  heart.dataset.id = song.id;
  heart.setAttribute('aria-label', 'เพลงโปรด ' + song.title);
  paintHeart(heart);
  li.append(open, heart,
    iconButton('list', 'ใส่เพลย์ลิสต์ ' + song.title, () => choosePlaylist(song)),
    iconButton('plus', 'เก็บเข้ารายการร้อง ' + song.title, () => addToQueue(song)),
    ...extra,
    iconButton('play', 'ร้อง ' + song.title, () => openSong(slim(song)), 'playButton'));
  if (!song.ready) {
    // Resting on a song is a strong hint: start its slow YouTube step before the click.
    let timer;
    li.addEventListener('pointerenter', () => { timer = setTimeout(prefetch, 300, song); });
    li.addEventListener('pointerleave', () => clearTimeout(timer));
  }
  return li;
}

/* ---------- views ---------- */

let view = { name: 'home' }, results = [], searched = '';
const TITLES = { search: 'ค้นหาเพลง', hits: 'เพลงฮิต', new: 'เพลงใหม่', favorites: 'เพลงโปรด', history: 'ประวัติการร้อง' };

async function show(name, arg) {
  const mine = view = { name, arg };
  tell('');
  for (const b of $('side').querySelectorAll('[data-view]')) {
    if (b.dataset.view === name || (b.dataset.view === 'home' && ['hits', 'new', 'playlists', 'playlist'].includes(name))) b.setAttribute('aria-current', 'page');
    else b.removeAttribute('aria-current');
  }
  $('viewHome').hidden = name !== 'home';
  $('viewQueue').hidden = name !== 'queue';
  $('viewPlaylists').hidden = name !== 'playlists';
  $('viewList').hidden = !(name in TITLES) && name !== 'playlist';
  if (name === 'home') return loadLibrary();
  if (name === 'playlists') return drawPlaylists();
  if (name === 'queue') return;

  $('listTools').replaceChildren();
  $('listEmpty').textContent = '';
  const fill = (rows, empty, options = () => ({})) => {
    $('list').replaceChildren(...rows.map((s, i) => songRow(s, options(s, i))));
    $('listEmpty').textContent = rows.length ? '' : empty;
  };
  if (name === 'playlist') {
    const list = saved.playlists[arg];
    $('listTitle').textContent = list.name;
    const all = el('button', 'primary', 'ร้องทั้งเพลย์ลิสต์'), del = el('button', '', 'ลบเพลย์ลิสต์');
    all.disabled = !list.songs.length;
    all.addEventListener('click', () => {
      const have = new Set(queue.map(s => s.id));
      saveQueue([...queue, ...list.songs.filter(s => !have.has(s.id)).map(s => ({ ...s, state: 'queued', progress: 0 }))]);
      show('queue');
    });
    del.addEventListener('click', () => {
      if (!confirm(`ลบเพลย์ลิสต์ "${list.name}"? เพลงในเครื่องไม่ถูกลบ`)) return;
      saved.playlists.splice(arg, 1);
      store();
      show('playlists');
    });
    $('listTools').append(all, del);
    fill(list.songs, 'ยังไม่มีเพลง กดไอคอนเพลย์ลิสต์ที่เพลงไหนก็ได้เพื่อเพิ่ม', (s, i) => ({
      extra: [iconButton('close', 'เอาออกจากเพลย์ลิสต์ ' + s.title, () => { list.songs.splice(i, 1); store(); show('playlist', arg); })],
    }));
    return;
  }
  $('listTitle').textContent = name === 'search' && searched ? `ผลการค้นหา “${searched}”` : TITLES[name];
  if (name === 'search') { fill(results, searched ? 'ไม่พบเพลง ลองใช้คำอื่น' : 'พิมพ์ชื่อเพลง ศิลปิน หรือวางลิงก์ YouTube ด้านบน'); return; }
  if (name === 'favorites') { fill(saved?.favorites ?? [], 'กดหัวใจที่เพลงไหนก็ได้ เพลงนั้นจะมาอยู่ที่นี่'); return; }
  if (name === 'history') {
    fill(saved?.history ?? [], 'ยังไม่ได้ร้องเพลงไหน');
    if (saved?.history.length) {
      const clear = el('button', '', 'ล้างประวัติ');
      clear.addEventListener('click', () => { saved.history = []; store(); show('history'); });
      $('listTools').append(clear);
    }
    return;
  }
  $('list').replaceChildren();
  $('listEmpty').textContent = 'กำลังโหลดรายการเพลง…';
  try {
    const rows = await api('/api/charts/' + name);
    if (view === mine) fill(rows, 'โหลดรายการเพลงไม่ได้ ลองใหม่ภายหลัง');
  } catch (err) { if (view === mine) $('listEmpty').textContent = err.message; }
}

for (const b of document.querySelectorAll('[data-view]')) {
  b.addEventListener('click', () => {
    show(b.dataset.view);
    if (b.dataset.view === 'search') $('query').focus();
  });
}

$('searchForm').addEventListener('submit', async e => {
  e.preventDefault();
  const q = $('query').value.trim();
  if (!q) return;
  tell('กำลังค้นหา…');
  try {
    results = await api('/api/search?q=' + encodeURIComponent(q));
    searched = q;
    show('search');
    if (results.length && !results[0].ready) prefetch(results[0]);
  } catch (err) { tell(err.message); }
});

/* ---------- home: popular songs and songs on this computer ---------- */

async function loadPopular() {
  try {
    const rows = await api('/api/charts/hits');
    $('popular').replaceChildren(...rows.slice(0, 3).map(s => songRow(s)));
    $('popularEmpty').hidden = true;
  } catch (err) { $('popularEmpty').textContent = err.message; }
}

async function loadLibrary() {
  try {
    const songs = await api('/api/songs');
    $('libraryEmpty').hidden = songs.length > 0;
    $('library').replaceChildren(...songs.map(song => songRow({ ...song, ready: true }, {
      note: song.hasLyrics ? 'พร้อมร้อง' : song.aiBusy ? 'AI กำลังหาเนื้อร้อง' : 'ไม่มีเนื้อร้อง',
      extra: [iconButton('trash', 'ลบออกจากเครื่อง ' + song.title, async () => {
        if (!confirm(`ลบ "${song.title}" ออกจากเครื่อง?`)) return;
        try {
          if (queue.some(s => s.id === song.id)) await saveQueue(queue.filter(s => s.id !== song.id));
          await api('/api/songs/' + song.id, { method: 'DELETE' });
        } catch (err) { tell(err.message); }
        loadLibrary();
      })],
    })));
  } catch (err) { tell(err.message); }
}

/* ---------- playlists ---------- */

function drawPlaylists() {
  $('playlists').replaceChildren(...(saved?.playlists ?? []).map((p, i) => {
    const li = el('li'), b = el('button', 'playlistCard');
    b.append(icon('list'), el('span', 'name', p.name), el('span', 'sub', `${p.songs.length} เพลง`));
    b.addEventListener('click', () => show('playlist', i));
    li.append(b);
    return li;
  }));
  $('playlistsEmpty').hidden = !!saved?.playlists.length;
}
function newPlaylist(name) {
  name = name.trim().slice(0, 80);
  if (!name || !saved) return null;
  let list = saved.playlists.find(p => p.name === name);
  if (!list) saved.playlists.push(list = { name, songs: [] });
  return list;
}
$('playlistForm').addEventListener('submit', e => {
  e.preventDefault();
  if (!newPlaylist($('playlistName').value)) return;
  $('playlistName').value = '';
  store();
  drawPlaylists();
});

let choosing = null;
function choosePlaylist(song) {
  if (!saved) return;
  choosing = song;
  $('pickSong').textContent = song.title;
  $('pickName').value = '';
  $('pickLists').replaceChildren(...saved.playlists.map(p => {
    const li = el('li');
    const has = p.songs.some(s => s.id === song.id);
    const b = el('button', '', p.name + (has ? ' (มีเพลงนี้แล้ว)' : ''));
    b.disabled = has;
    b.addEventListener('click', () => putIn(p));
    li.append(b);
    return li;
  }));
  $('pickDialog').showModal();
}
function putIn(list) {
  if (!list.songs.some(s => s.id === choosing.id)) list.songs.push(slim(choosing));
  store();
  $('pickDialog').close();
  tell(`เพิ่มใน “${list.name}” แล้ว`);
}
$('pickForm').addEventListener('submit', e => {
  e.preventDefault();
  const list = newPlaylist($('pickName').value);
  if (list) putIn(list);
});
$('pickClose').addEventListener('click', () => $('pickDialog').close());

/* ---------- status, top right ---------- */

const AI_STEPS = { wait: 'รอหาเนื้อร้อง', search: 'กำลังค้นหาเนื้อร้อง', model: 'กำลังโหลด AI ฟังเสียงร้อง (3.1 GB ครั้งเดียว)', listen: 'AI กำลังฟังและวางเนื้อร้อง' };
const aiText = ai => AI_STEPS[ai.state] + (ai.progress > 0 && ['model', 'listen'].includes(ai.state) ? ` ${Math.round(ai.progress * 100)}%` : '');
let ai = { left: 0 };

function drawStatus() {
  const left = queue.filter(s => !['done', 'error'].includes(s.state)).length;
  $('status').classList.toggle('busy', left > 0 || ai.left > 0);
  $('statusText').textContent = left ? `กำลังเตรียม ${left} เพลง` : ai.left ? `${aiText(ai)}` : 'พร้อมร้อง';
  $('queueCount').hidden = !queue.length;
  $('queueCount').textContent = queue.length;
}
$('status').addEventListener('click', () => show('queue'));

async function pollAi() {
  for (;;) {
    if (!song) {
      try {
        const now = await api('/api/ai');
        const changed = now.left !== ai.left;
        ai = now;
        drawStatus();
        if (changed && view.name === 'home') loadLibrary();
      } catch { /* the server is restarting; try again */ }
    }
    await sleep(ai.left ? 1500 : 4000);
  }
}

/* ---------- start ---------- */

api('/api/collections').then(c => { saved = c; for (const b of document.querySelectorAll('.heart')) paintHeart(b); })
  .catch(err => tell(err.message));
loadLibrary();
loadPopular();
api('/api/queue').then(items => { queue = items; drawQueue(); }).catch(() => {}).finally(pollQueue);
pollAi();
requestAnimationFrame(frame);
