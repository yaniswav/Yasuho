// The page shows its ticket once, draws what the bot sends, and asks it for each action.
// It holds no rule: the bot checks every action, and says in words why it refuses one.
// Nothing received is ever used as HTML: every text goes through textContent.
const $ = (id) => document.getElementById(id);
const PLAY = 'M7 4.5v15L20 12z';
const PAUSE = 'M6 5h4v14H6zM14 5h4v14h-4z';
const PLUS = 'M10.8 5h2.4v5.8H19v2.4h-5.8V19h-2.4v-5.8H5v-2.4h5.8z';
const mouse = matchMedia('(hover: hover)');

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
let tries = 0, again = 0;  // sign-ins the bot had no time for, and the next one
let adding = false;  // the search is open
let answer = 'said';  // the line the bot's answer goes to
let slow = '', later = [];  // a search or a lookup of lyrics, and what was pressed during it
let verses = null;  // the lyrics on screen: their song, their lines, the one being sung
const still = matchMedia('(prefers-reduced-motion: reduce)');
// Low because of its keyboard, not because it is the small tile.
const keyboard = matchMedia('(pointer: coarse) and (min-width: 480px), (pointer: coarse) and (max-aspect-ratio: 3/2)');

function speak(next) {
  words = next;
  document.documentElement.lang = words.lang;
  for (const node of document.querySelectorAll('[data-word]')) node.textContent = words[node.dataset.word];
  for (const node of document.querySelectorAll('[data-label]')) name(node, words[node.dataset.label]);
}

function name(node, text) {
  node.setAttribute('aria-label', text);
  if (node.tagName === 'BUTTON') node.title = text;
  if (node.type === 'search') node.placeholder = text;
}

// The search stays open when the music ends: somebody may be typing.
function view() {
  $('player').hidden = !(state || adding);
  $('notice').hidden = !$('player').hidden;
  $('waiting').hidden = adding;
  $('add').hidden = !adding;
  document.body.classList.toggle('adding', adding);
  document.body.classList.toggle('empty', !state);
}

function openAdd(open) {
  if (open === adding) return;
  const inside = $('add').contains(document.activeElement);
  adding = open;
  view();
  if (open) {
    scrollTo(0, 0);
    // With a finger, the keyboard only comes up when the field is touched.
    $(mouse.matches ? 'search' : 'add-title').focus({ preventScroll: true });
    if (mouse.matches) $('search').select();  // the next words replace the last ones
    return;
  }
  answer = 'said';  // one still on its way shows there
  tell('');
  if (inside) $(state ? 'add-open' : 'add-idle').focus();
}

function notice(title, text = '', { retry = false, busy = false, add = false } = {}) {
  state = null;
  seek.drop();
  volume.drop();
  $('notice-title').textContent = title;
  $('notice-text').textContent = text;
  $('busy').hidden = !busy;
  $('retry').hidden = !retry;
  $('retry').textContent = words.retry;
  $('add-idle').hidden = !add;
  if (!add) adding = false;
  view();
  document.body.style.removeProperty('--cover');
}

function online(yes) {
  if (!yes) { seek.drop(); volume.drop(); redraw(); }  // then the clock stops
  document.body.classList.toggle('offline', !yes);
  $('link').textContent = yes ? '' : words.reconnecting;
  if (!yes) $('add-said').textContent = words.reconnecting;
  else if ($('add-said').textContent === words.reconnecting) $('add-said').textContent = '';
  enable();
}

// Greyed buttons still answer a click: the bot says why it refuses.
function enable() {
  if (!state) return;
  const { can } = state, on = !document.body.classList.contains('offline');
  $('previous').setAttribute('aria-disabled', !(on && can.previous));
  $('toggle').setAttribute('aria-disabled', !(on && can.control));
  $('next').setAttribute('aria-disabled', !(on && can.next));
  $('shuffle').setAttribute('aria-disabled', !(on && can.shuffle));
  $('loop').setAttribute('aria-disabled', !(on && can.control));
  $('favorite').setAttribute('aria-disabled', !on);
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

function send(what, to, n = state?.n ?? 0) {
  if (asking || !(state || adding) || document.body.classList.contains('offline') || socket.readyState !== WebSocket.OPEN) return false;
  asking = setTimeout(lost, 15000);  // the bot answers within 10 s
  slow = what === 'search' || what === 'lyrics' ? what : '';
  answer = what === 'search' || what === 'add' ? 'add-said' : 'said';
  socket.send(JSON.stringify({ do: what, n, to }));
  return true;
}

function press(button, what, to) {
  // These two can take seconds. What is pressed meanwhile goes right after, in order, for
  // the song it was pressed on; an add would aim at the list the search is replacing.
  if (asking && (slow || later.length)) {
    const searching = slow === 'search' || later.some(([, one]) => one === 'search');
    if (what === slow || (what === 'add' && searching)) return false;
    later = [...later.filter(([one]) => one !== button), [button, what, to, state?.n]];
    button.classList.add('waiting');
    return false;
  }
  if (!send(what, to)) return false;
  tell('');  // the same sentence twice would be read aloud once
  button.classList.add('waiting');
  return true;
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
  later = [];
  for (const button of document.querySelectorAll('.waiting')) button.classList.remove('waiting');
}

// The answer takes the place of the lasting reason: they are often the same sentence.
function tell(text) {
  clearTimeout(tell.timer);
  for (const line of ['said', 'add-said']) $(line).textContent = line === answer ? text : '';
  $('why').hidden = !state?.why || $('said').textContent !== '';
  // Where a song landed stays until the next action.
  if ($('said').textContent) tell.timer = setTimeout(tell, 5000, '');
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
  if (!answer.ok) throw Object.assign(new Error(`refused: ${answer.status}`), { busy: [429, 502, 503].includes(answer.status) });
  return answer.json();
}

async function start() {
  $('retry').hidden = true;  // one sign-in at a time
  clearTimeout(again);
  try {
    if (!config) {
      config = await findConfig();
      speak(config.words);
    }
    if (!new URLSearchParams(location.search).has('frame_id')) return notice(words.outside, words.outside_text);
    if (!state && !adding) notice(words.connecting, '', { busy: true });
    sdk ??= await openSdk();
    const session = await signIn();
    tries = 0;
    speak(session.words);
    connect(session.ticket);
  } catch (error) {
    console.warn('Yasuho:', error?.message ?? error);
    notice(words.failed, words.failed_text, { retry: true });
    // Too many at once, as after a restart of the bot: come back alone, not all together.
    if (error?.busy && tries++ < 3) again = setTimeout(start, 10000 + Math.random() * 50000);
  }
}

function connect(ticket) {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  const opened = performance.now();
  reconnect = () => connect(ticket);
  // The bot forgets the songs found with the connection.
  if ($('found').contains(document.activeElement)) $('add-title').focus({ preventScroll: true });
  $('found').replaceChildren();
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
    // Every wait is partly by chance: all the pages lose the bot at the same moment.
    if (code === 4001) return setTimeout(start, performance.now() - opened < 10000 ? 5000 + Math.random() * 10000 : 0);
    setTimeout(reconnect, Math.min(1000 * 2 ** retries++, 10000) * (0.5 + Math.random()));
  };
}

function receive(message) {
  if (message.t === 'said') {
    const [next, ...rest] = later;
    settle();
    if (message.text) tell(message.text);  // first: what is sent next changes its line
    if (next && send(...next.slice(1))) {
      later = rest;
      for (const [button] of [next, ...rest]) button.classList.add('waiting');
    }
    seek.answered();
    volume.answered();
    return redraw();
  }
  if (message.t === 'found') return results(message.songs);
  if (message.t === 'lyrics') return sing(message);
  // The bot has lost Discord for a moment: keep what is on screen.
  if (message.t === 'offline') return state || adding ? online(false) : notice(words.reconnecting, '', { busy: true });
  online(true);
  if (message.t === 'nowhere') return notice(words.nowhere, words.nowhere_text);
  if (message.t === 'closed') return notice(words.closed, words.closed_text);
  if (message.t === 'idle') return notice(words.idle, words.idle_text, { add: message.can?.add });
  show(message);
}

function clock(seconds) {
  const s = Math.floor(seconds), h = Math.floor(s / 3600);
  const minutes = Math.floor(s / 60) % 60, rest = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(minutes).padStart(2, '0')}:${rest}` : `${minutes}:${rest}`;
}

// The addresses to try for a picture, the best first.
function sources(path, large) {
  // Spotify's pictures say their size: 640, 300 or 64 pixels wide.
  const spotify = /^\/scdn\/image\/ab67616d0000b273/;
  if (!large && spotify.test(path ?? '')) return [path.replace('0000b273', '00001e02'), path];
  const video = /^\/ytimg\/vi\/([\w-]+)\//.exec(path ?? '')?.[1];
  if (!video) return path ? [path] : [];
  return (large ? ['hq720', 'mqdefault'] : ['mqdefault']).map((size) => `/ytimg/vi/${video}/${size}.jpg`);
}

function draw(img, path, large = false) {
  const left = sources(path, large);
  const next = () => {
    const source = left.shift();
    if (source) img.src = prefix + source;
    else { img.hidden = true; img.removeAttribute('src'); if (large) img.parentElement.classList.remove('square'); }
  };
  img.onerror = next;
  img.onload = () => {
    // Without that picture, YouTube answers with a small grey one.
    if (path.startsWith('/ytimg') && img.naturalWidth <= 120) return next();
    img.hidden = false;
    if (large) img.parentElement.classList.toggle('square', img.naturalWidth < img.naturalHeight * 1.2);
    if (large) document.body.style.setProperty('--cover', `url("${img.src}")`);
  };
  if (large) document.body.style.removeProperty('--cover');
  img.hidden = true;
  next();
}

function show(next) {
  const before = state;
  state = next;
  receivedAt = performance.now();
  const { now } = next;
  $('add-open').hidden = !next.can.add;
  if (!next.can.add) adding = false;
  view();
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
  name($('loop'), `${words.loop}: ${[words.loop_0, words.loop_1, words.loop_2][next.loop]}`);
  $('loop').classList.toggle('on', next.loop > 0);
  $('loop-one').toggleAttribute('hidden', next.loop !== 2);
  $('favorite').setAttribute('aria-pressed', next.liked);
  if (verses && verses.n !== next.n) sing(null);
  $('why').textContent = next.why;
  $('why').hidden = !next.why || $('said').textContent !== '';
  enable();
  if (!before || before.now.cover !== now.cover || before.now.title !== now.title) draw($('cover'), now.cover, true);

  const queue = JSON.stringify([next.queue, next.can.control]);
  if (queue !== queueShown) {
    queueShown = queue;
    const focused = $('queue').contains(document.activeElement) && document.activeElement.dataset.id;
    $('queue').replaceChildren(...next.queue.map((song) => row(song, next.can.control)));
    // A song that left the list takes its button with it: the title is a safe place to go on from.
    if (focused) ($('queue').querySelector(`[data-id="${focused}"]`) ?? $('queue-title')).focus({ preventScroll: true });
  }
  $('empty').hidden = next.queue.length > 0;
  $('more').hidden = !next.more;
  $('more').textContent = words.more.replace('{count}', next.more);
  redraw();
}

function icon(shape) {
  const svg = $('toggle').firstElementChild.cloneNode(true);
  svg.firstElementChild.removeAttribute('id');
  svg.firstElementChild.setAttribute('d', shape);
  return svg;
}

function row(song, playable) {
  const item = document.createElement('li');
  // Only the picture is a button: a thumb scrolling the list must not change everybody's song.
  const thumb = document.createElement(playable ? 'button' : 'div');
  thumb.className = 'thumb';
  const img = document.createElement('img');
  img.alt = '';
  thumb.append(img);
  draw(img, song.cover);
  if (playable) {
    thumb.append(icon(PLAY));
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

// A song is asked for by its place in this list: the bot keeps the songs themselves.
function results(songs) {
  $('found').replaceChildren(...songs.map((song, index) => {
    const item = row(song, false), button = document.createElement('button');
    button.className = 'add';
    button.append(icon(PLUS));
    name(button, `${words.add}: ${song.title}`);
    button.addEventListener('click', () => press(button, 'add', index));
    item.append(button);
    return item;
  }));
  $('found').scrollTop = 0;
  if (document.body.scrollHeight > innerHeight) scrollTo(0, 0);
}

function ask() {
  const text = $('search').value.trim();
  if (!text) return $('search').focus();
  // Without a mouse, the keyboard leaves its place to the songs.
  if (press($('search-go'), 'search', text) && !mouse.matches) $('add-title').focus({ preventScroll: true });
}

// The lyrics of this song, or null to go back to the button: they are only looked up on demand.
function sing(found) {
  if (found && found.n !== state?.n) return;
  const inside = document.activeElement === $('lyrics-show');
  verses = found && { n: found.n, lines: found.lines, at: null };
  const lines = found ? (found.lines.length ? found.lines.map(([, text]) => text) : found.text.split('\n')) : [];
  $('lines').replaceChildren(...lines.map((text) => {
    const line = document.createElement('p');
    line.textContent = text.trim() || (found.lines.length ? '♪' : '');
    return line;
  }));
  const none = !lines.some((text) => text.trim());
  $('lines').hidden = none;
  $('lines').scrollTop = 0;
  // Timed lines follow the song by themselves; a plain text is scrolled by hand.
  $('lines').classList.toggle('timed', Boolean(found?.lines.length));
  $('lines').tabIndex = found?.lines.length ? -1 : 0;
  $('lyrics-none').textContent = found && none ? words.no_lyrics : '';
  $('lyrics-source').hidden = none || !found.source;
  $('lyrics-source').textContent = words.lyrics_from.replace('{source}', found?.source ?? '');
  // Nothing found can also be a service that did not answer: the button stays.
  $('lyrics-show').hidden = !none;
  if (!none && inside) $('lyrics-title').focus({ preventScroll: true });
  follow(true);
}

function follow(jump = false) {
  if (!verses?.lines.length || !state) return;
  const now = elapsed();
  let at = verses.lines.length - 1;
  while (at >= 0 && verses.lines[at][0] > now) at--;
  if (at === verses.at) return;
  const box = $('lines');
  box.children[verses.at]?.classList.remove('sung');
  verses.at = at;
  const line = box.children[Math.max(at, 0)];
  if (at >= 0) line.classList.add('sung');
  // The line before stays in sight.
  const top = line.offsetTop - (line.previousElementSibling?.offsetHeight ?? 0) - 12;
  box.scrollTo({ top, behavior: jump || still.matches ? 'auto' : 'smooth' });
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

function elapsed() {
  const moved = state.paused ? 0 : (performance.now() - receivedAt) / 1000;
  return Math.min(state.position + moved, state.now.length ?? Infinity);
}

function progress(spoken) {
  if (!state || document.body.classList.contains('offline')) return;
  follow();
  if (!seek.held) place(elapsed(), spoken);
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
$('shuffle').addEventListener('click', () => press($('shuffle'), 'shuffle'));
$('loop').addEventListener('click', () => press($('loop'), 'loop', (state.loop + 1) % 3));  // as the panel does
$('favorite').addEventListener('click', () => press($('favorite'), 'favorite', state.liked ? 0 : 1));
$('lyrics-show').addEventListener('click', () => press($('lyrics-show'), 'lyrics'));
for (const button of ['add-open', 'add-idle']) $(button).addEventListener('click', () => openAdd(true));
$('add-close').addEventListener('click', () => openAdd(false));
$('search-go').addEventListener('click', ask);
$('add').addEventListener('keydown', (event) => {
  // Both keys also end a word being written in Japanese or Chinese (229: Safari).
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === 'Enter' && event.target === $('search')) ask();
  if (event.key === 'Escape') { event.preventDefault(); openAdd(false); }
});
// The small tile has no room for a search.
addEventListener('resize', () => {
  const typing = keyboard.matches && $('add').contains(document.activeElement);
  if (matchMedia('(max-height: 300px)').matches && !typing) openAdd(false);
});
$('retry').addEventListener('click', () => { tries = 0; start(); });
// A screen reader reads the slider it is on at each change: not for the clock alone.
setInterval(() => progress(document.activeElement !== $('bar')), 250);
start();
