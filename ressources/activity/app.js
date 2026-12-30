// The page shows its ticket once, draws what the bot sends, and asks it for each action.
// It holds no rule: the bot checks every action, and says in words why it refuses one.
// Nothing received is ever used as HTML: every text goes through textContent.
const $ = (id) => document.getElementById(id);
const PLAY = 'M7 4.5v15L20 12z';
const PAUSE = 'M6 5h4v14H6zM14 5h4v14h-4z';

// The bot sends every text in the right language. These are for when it can't be reached.
let words = {
  failed: "That didn't work",
  failed_text: "The player can't be reached right now. Try again in a moment.",
  retry: 'Try again',
};
let config, sdk, socket, prefix = '';
let state = null, receivedAt = 0, retries = 0;
let queueShown = '';
let asking = 0;  // the timer of an action waiting for the bot's answer
let reconnect = null;

function speak(next) {
  words = next;
  document.documentElement.lang = words.lang;
  for (const node of document.querySelectorAll('[data-word]')) node.textContent = words[node.dataset.word];
  for (const node of document.querySelectorAll('[data-label]')) name(node, words[node.dataset.label]);
}

function name(node, text) {
  node.setAttribute('aria-label', text);
  if (node.tagName === 'BUTTON') node.title = text;
}

function notice(title, text = '', { retry = false, busy = false } = {}) {
  state = null;
  seek.drop();
  volume.drop();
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
  if (!yes) { seek.drop(); volume.drop(); redraw(); }  // then the clock stops
  document.body.classList.toggle('offline', !yes);
  $('link').textContent = yes ? '' : words.reconnecting;
  enable();
}

// Greyed buttons still answer a click: the bot says why it refuses.
function enable() {
  if (!state) return;
  const { can } = state, on = !document.body.classList.contains('offline');
  $('previous').setAttribute('aria-disabled', !(on && can.previous));
  $('toggle').setAttribute('aria-disabled', !(on && can.control));
  $('next').setAttribute('aria-disabled', !(on && can.next));
  for (const [slider, input] of [[seek, $('bar')], [volume, $('level')]]) {
    const off = !(on && can.control);
    // Greying a slider takes the keyboard away from it: give it back after a short cut.
    if (off && document.activeElement === input) slider.focused = true;
    input.disabled = off;
    if (off) slider.drop();
    else if (slider.focused) {
      slider.focused = false;
      if (document.activeElement === document.body) input.focus({ preventScroll: true });
    }
  }
}

function send(what, to) {
  if (asking || !state || document.body.classList.contains('offline') || socket.readyState !== WebSocket.OPEN) return false;
  asking = setTimeout(lost, 15000);  // the bot answers within 10 s
  socket.send(JSON.stringify({ do: what, n: state.n, to }));
  return true;
}

function press(button, what, to) {
  if (!send(what, to)) return;
  tell('');  // the same sentence twice would be read aloud once
  button.classList.add('waiting');
}

// A phone can lose the network without its connection noticing: start a new one.
function lost() {
  receive({ t: 'offline' });
  settle();
  tell(words.failed);
  const dead = socket;
  reconnect();
  dead.close();
}

function settle() {
  clearTimeout(asking);
  asking = 0;
  document.querySelector('.waiting')?.classList.remove('waiting');
}

// The answer takes the place of the lasting reason: they are often the same sentence.
function tell(text) {
  clearTimeout(tell.timer);
  $('said').textContent = text;
  $('why').hidden = !state?.why || text !== '';
  if (text) tell.timer = setTimeout(tell, 5000, '');
}

// A slider follows the bot, except from the member's first move to the bot's answer.
function slider(input, what, preview) {
  let held = false, ready = false, sent = false, pressed = false, dead = false, timer;
  const self = {
    get held() { return held; },
    drop() { clearTimeout(timer); held = ready = sent = false; },
    // Nothing more counts until the finger or the key is up.
    lose() { self.drop(); dead = pressed; },
    answered() { if (sent) self.drop(); else if (ready) push(); },
  };
  function push() {
    ready = asking !== 0;  // then answered() tries again
    if (ready) return;
    sent = send(what, Number(input.value));
    if (!sent) { self.drop(); redraw(); }
  }
  function commit() {
    if (!held || sent) return;
    clearTimeout(timer);
    timer = setTimeout(push, 300);  // a held arrow key is one action
  }
  input.addEventListener('input', () => {
    if (!state) return;
    if (dead) return redraw();
    self.drop();
    held = true;
    if (!asking) tell('');
    preview(Number(input.value));
  });
  input.addEventListener('change', commit);
  for (const down of ['pointerdown', 'keydown']) input.addEventListener(down, () => { pressed = true; });
  // Back where it started, a slider fires no change: the release counts too.
  addEventListener('pointerup', () => { if (pressed) commit(); pressed = dead = false; });
  addEventListener('keyup', () => { pressed = dead = false; });
  input.addEventListener('pointercancel', () => { pressed = dead = false; self.drop(); redraw(); });
  return self;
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
  reconnect = () => connect(ticket);
  const current = socket = new WebSocket(`${scheme}://${location.host}${prefix}/api/ws`);
  current.onopen = () => current.send(JSON.stringify({ ticket }));
  current.onmessage = (event) => {
    if (current !== socket) return;
    retries = 0;
    receive(JSON.parse(event.data));
  };
  current.onclose = ({ code }) => {
    if (current !== socket) return;
    settle();
    if (code === 4003) return notice(words.full, '', { retry: true });
    if (code === 4004) return notice(words.elsewhere, '', { retry: true });
    receive({ t: 'offline' });
    // A ticket refused at once would be again: leave a pause before a new sign-in.
    if (code === 4001) return setTimeout(start, performance.now() - opened < 10000 ? 5000 : 0);
    setTimeout(reconnect, Math.min(1000 * 2 ** retries++, 10000));
  };
}

function receive(message) {
  if (message.t === 'said') {
    settle();
    seek.answered();
    volume.answered();
    if (message.text) tell(message.text);
    return redraw();
  }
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
  $('title').textContent = $('title').title = now.title;
  $('author').textContent = now.author;
  $('length').textContent = now.length === null ? words.live : clock(now.length);
  $('bar').hidden = now.length === null;
  $('bar').max = now.length ?? 0;
  if (before && before.n !== next.n) seek.lose();  // that move aimed at the other song
  document.body.classList.toggle('paused', next.paused);
  $('toggle-icon').setAttribute('d', next.paused ? PLAY : PAUSE);
  name($('toggle'), next.paused ? words.resume : words.pause);
  $('why').textContent = next.why;
  $('why').hidden = !next.why || $('said').textContent !== '';
  enable();
  if (!before || before.now.cover !== now.cover || before.now.title !== now.title) draw($('cover'), now.cover, true);

  const queue = JSON.stringify([next.queue, next.can.control]);
  if (queue !== queueShown) {
    queueShown = queue;
    const focused = $('queue').contains(document.activeElement) && document.activeElement.dataset.id;
    $('queue').replaceChildren(...next.queue.map(row));
    // A song that left the list takes its button with it: the title is a safe place to go on from.
    if (focused) ($('queue').querySelector(`[data-id="${focused}"]`) ?? $('queue-title')).focus({ preventScroll: true });
  }
  $('empty').hidden = next.queue.length > 0;
  $('more').hidden = !next.more;
  $('more').textContent = words.more.replace('{count}', next.more);
  redraw();
}

function row(song) {
  const item = document.createElement('li');
  // Only the picture is a button: a thumb scrolling the list must not change everybody's song.
  const thumb = document.createElement(state.can.control ? 'button' : 'div');
  thumb.className = 'thumb';
  const img = document.createElement('img');
  img.alt = '';
  thumb.append(img);
  draw(img, song.cover);
  if (state.can.control) {
    const icon = $('toggle').firstElementChild.cloneNode(true);
    icon.firstElementChild.removeAttribute('id');
    icon.firstElementChild.setAttribute('d', PLAY);
    thumb.append(icon);
    thumb.dataset.id = song.id;
    name(thumb, `${words.play}: ${song.title}`);
    thumb.addEventListener('click', () => press(thumb, 'play', song.id));
  }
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

function fill(input, value) {
  input.value = value;
  input.style.setProperty('--at', input.value / input.max);
}

function place(position, spoken = true) {
  $('elapsed').textContent = clock(position);
  const { length } = state.now, bar = $('bar');
  if (length === null) return;
  fill(bar, Math.floor(position));
  if (spoken) bar.setAttribute('aria-valuetext', `${clock(position)} / ${clock(length)}`);
}

function loudness(percent) {
  fill($('level'), percent);
  $('level').setAttribute('aria-valuetext', `${percent}%`);
  // Always three characters wide, or the slider would move under the finger.
  $('volume-text').textContent = `${words.volume} ${String(percent).padStart(3, '\u2007')}%`;
}

function progress(spoken) {
  if (!state || seek.held || document.body.classList.contains('offline')) return;
  const moved = state.paused ? 0 : (performance.now() - receivedAt) / 1000;
  place(Math.min(state.position + moved, state.now.length ?? Infinity), spoken);
}

function redraw() {
  progress();
  if (state && !volume.held) loudness(state.volume);
}

const seek = slider($('bar'), 'seek', place);
const volume = slider($('level'), 'volume', loudness);
$('previous').addEventListener('click', () => press($('previous'), 'previous'));
$('toggle').addEventListener('click', () => press($('toggle'), state.paused ? 'resume' : 'pause'));
$('next').addEventListener('click', () => press($('next'), 'next'));
// On an iPhone, Discord can cover the page with its bars without giving their size.
// Opened from a voice channel the page fills the screen; from a text channel it starts
// under the clock.
let fullScreen = false;
function clearBars() {
  const root = document.documentElement.style;
  root.removeProperty('--top');
  root.removeProperty('--bottom');
  if (!matchMedia('(pointer: coarse) and (max-width: 760px) and (min-height: 301px)').matches) return;
  fullScreen ||= innerHeight >= screen.height - 8;  // kept when the keyboard shrinks the page
  const known = parseFloat(getComputedStyle(document.body).paddingTop) > 16;
  if (!known) root.setProperty('--top', fullScreen ? '62px' : '48px');
  // Room to scroll the last song above Discord's buttons.
  if (fullScreen) root.setProperty('--bottom', '130px');
}

$('retry').addEventListener('click', start);
addEventListener('resize', clearBars);
clearBars();
// A screen reader reads the slider it is on at each change: not for the clock alone.
setInterval(() => progress(document.activeElement !== $('bar')), 250);
start();
