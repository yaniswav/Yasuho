// Read only: the page shows its ticket once, then draws what the bot sends.
// Nothing received is ever used as HTML: every text goes through textContent.
const $ = (id) => document.getElementById(id);

// The bot sends every text in the right language. These are for when it can't be reached.
let words = {
  failed: "That didn't work",
  failed_text: "The player can't be reached right now. Try again in a moment.",
  retry: 'Try again',
};
let config, sdk, socket, prefix = '';
let state = null, receivedAt = 0, retries = 0;
let queueShown = '';

function speak(next) {
  words = next;
  document.documentElement.lang = words.lang;
  for (const node of document.querySelectorAll('[data-word]')) node.textContent = words[node.dataset.word];
  for (const node of document.querySelectorAll('[data-label]')) node.setAttribute('aria-label', words[node.dataset.label]);
}

function notice(title, text = '', { retry = false, busy = false } = {}) {
  state = null;
  $('notice-title').textContent = title;
  $('notice-text').textContent = text;
  $('busy').hidden = !busy;
  $('retry').hidden = !retry;
  $('retry').textContent = words.retry;
  $('notice').hidden = false;
  $('player').hidden = true;
  $('glow').style.backgroundImage = 'none';
}

function online(yes) {
  document.body.classList.toggle('offline', !yes);
  $('link').textContent = yes ? '' : words.reconnecting;
}

const within = (promise, ms) => Promise.race([
  promise,
  new Promise((_, no) => setTimeout(() => no(new Error('timeout')), ms)),
]);

// Discord's proxy may want /.proxy in front of every address: try without it first.
async function findConfig() {
  for (const candidate of ['', '/.proxy']) {
    try {
      const answer = await fetch(`${candidate}/api/config?lang=${encodeURIComponent(navigator.language)}`);
      if (answer.ok) { prefix = candidate; return await answer.json(); }
    } catch { /* try the next one */ }
  }
  throw new Error('no answer');
}

async function openSdk() {
  const { DiscordSDK } = await import('./sdk.js');
  const made = new DiscordSDK(config.client_id);
  await within(made.ready(), 20000);
  return made;
}

async function signIn() {
  const { code } = await within(sdk.commands.authorize({
    client_id: config.client_id, response_type: 'code', state: '', prompt: 'none', scope: ['identify'],
  }), 120000);
  const answer = await fetch(`${prefix}/api/session`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code }),
  });
  if (!answer.ok) throw new Error(`refused: ${answer.status}`);
  return answer.json();
}

async function start() {
  $('retry').hidden = true;  // one sign-in at a time
  try {
    if (!config) {
      config = await findConfig();
      speak(config.words);
    }
    if (!new URLSearchParams(location.search).has('frame_id')) return notice(words.outside, words.outside_text);
    if (!state) notice(words.connecting, '', { busy: true });
    sdk ??= await openSdk();
    const session = await signIn();
    speak(session.words);
    connect(session.ticket);
  } catch (error) {
    console.warn('Yasuho:', error?.message ?? error);
    notice(words.failed, words.failed_text, { retry: true });
  }
}

function connect(ticket) {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  const opened = performance.now();
  const current = socket = new WebSocket(`${scheme}://${location.host}${prefix}/api/ws`);
  current.onopen = () => current.send(JSON.stringify({ ticket }));
  current.onmessage = (event) => {
    if (current !== socket) return;
    retries = 0;
    receive(JSON.parse(event.data));
  };
  current.onclose = ({ code }) => {
    if (current !== socket) return;
    if (code === 4003) return notice(words.full, '', { retry: true });
    if (code === 4004) return notice(words.elsewhere, '', { retry: true });
    receive({ t: 'offline' });
    // A ticket refused at once would be again: leave a pause before a new sign-in.
    if (code === 4001) return setTimeout(start, performance.now() - opened < 10000 ? 5000 : 0);
    setTimeout(() => connect(ticket), Math.min(1000 * 2 ** retries++, 10000));
  };
}

function receive(message) {
  // The bot has lost Discord for a moment: keep what is on screen.
  if (message.t === 'offline') return state ? online(false) : notice(words.reconnecting, '', { busy: true });
  online(true);
  if (message.t === 'nowhere') return notice(words.nowhere, words.nowhere_text);
  if (message.t === 'idle') return notice(words.idle, words.idle_text);
  show(message);
}

function clock(seconds) {
  const s = Math.floor(seconds), h = Math.floor(s / 3600);
  const minutes = Math.floor(s / 60) % 60, rest = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(minutes).padStart(2, '0')}:${rest}` : `${minutes}:${rest}`;
}

// The addresses to try for a picture, the best first.
function sources(path, large) {
  const video = /^\/ytimg\/vi\/([\w-]+)\//.exec(path ?? '')?.[1];
  if (!video) return path ? [path] : [];
  return (large ? ['hq720', 'mqdefault'] : ['mqdefault']).map((size) => `/ytimg/vi/${video}/${size}.jpg`);
}

function draw(img, path, large = false) {
  const left = sources(path, large);
  const next = () => {
    const source = left.shift();
    if (source) img.src = prefix + source;
    else { img.hidden = true; img.removeAttribute('src'); }
  };
  img.onerror = next;
  img.onload = () => {
    // Without that picture, YouTube answers with a small grey one.
    if (path.startsWith('/ytimg') && img.naturalWidth <= 120) return next();
    img.hidden = false;
    if (large) $('glow').style.backgroundImage = `url("${img.src}")`;
  };
  if (large) $('glow').style.backgroundImage = 'none';
  img.hidden = true;
  next();
}

function show(next) {
  const before = state;
  state = next;
  receivedAt = performance.now();
  const { now } = next;
  $('notice').hidden = true;
  $('player').hidden = false;
  $('status').textContent = next.paused ? words.paused : words.now;
  $('title').textContent = now.title;
  $('author').textContent = now.author;
  $('length').textContent = now.length === null ? words.live : clock(now.length);
  $('volume').textContent = `${words.volume} ${next.volume}%`;
  $('bar').hidden = now.length === null;
  $('bar').setAttribute('aria-valuemax', now.length ?? 0);
  document.body.classList.toggle('paused', next.paused);
  if (!before || before.now.cover !== now.cover || before.now.title !== now.title) draw($('cover'), now.cover, true);

  const queue = JSON.stringify(next.queue);
  if (queue !== queueShown) {
    queueShown = queue;
    $('queue').replaceChildren(...next.queue.map(row));
  }
  $('empty').hidden = next.queue.length > 0;
  $('more').hidden = !next.more;
  $('more').textContent = words.more.replace('{count}', next.more);
  progress();
}

function row(song) {
  const item = document.createElement('li');
  const thumb = document.createElement('div');
  thumb.className = 'thumb';
  const img = document.createElement('img');
  img.alt = '';
  thumb.append(img);
  draw(img, song.cover);
  const text = document.createElement('div');
  const title = document.createElement('b');
  title.textContent = song.title;
  const author = document.createElement('span');
  author.textContent = song.author;
  text.append(title, author);
  const length = document.createElement('time');
  length.textContent = song.length === null ? words.live : clock(song.length);
  item.append(thumb, text, length);
  return item;
}

function progress() {
  if (!state || document.body.classList.contains('offline')) return;
  const moved = state.paused ? 0 : (performance.now() - receivedAt) / 1000;
  const position = Math.min(state.position + moved, state.now.length ?? Infinity);
  $('elapsed').textContent = clock(position);
  if (state.now.length === null) return;
  $('bar').style.setProperty('--at', position / state.now.length);
  $('bar').setAttribute('aria-valuenow', Math.floor(position));
  $('bar').setAttribute('aria-valuetext', `${clock(position)} / ${clock(state.now.length)}`);
}

$('retry').addEventListener('click', start);
setInterval(progress, 250);
start();
