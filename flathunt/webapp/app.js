// The page inside Telegram. No build step and no framework: this file runs as it is.
//
// Listing texts come from strangers, so they only ever become text nodes (see `h`).
// Nothing here assigns innerHTML.

const tg = window.Telegram?.WebApp;
const $ = (selector, root = document) => root.querySelector(selector);

let me = null;                 // the answer of /api/me, with `prefs` as saved on the server
let draft = null;              // the filters on the screen, maybe not saved yet
const known = new Map();       // id -> listing, one shared object for every screen

// ---------------------------------------------------------------- building blocks

/** An element. Strings among the children become text nodes, never markup. */
function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value == null || value === false) continue;
    if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? '' : value);
  }
  el.append(...children.flat(Infinity).filter((child) => child != null && child !== false));
  return el;
}

function icon(name, cls = 'icon') {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', cls);
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.setAttribute('href', `#${name}`);
  svg.append(use);
  return svg;
}

const button = (label, onclick, cls = 'btn') => h('button', { type: 'button', class: cls, onclick }, label);
/** The box of a screen. It can take the focus, so that the keys scroll it, and has a name of
 *  its own: without one a screen reader reads out everything inside. */
const scroller = (label, ...content) => h('div', { class: 'scroll', tabindex: '-1', role: 'group', 'aria-label': label }, ...content);

const digits = (n) => String(Math.round(n)).replace(/\B(?=(\d{3})+$)/g, '\u00a0');
const money = (n) => `${digits(n)}\u00a0₴`;
/** A median is an estimate and should look like one. */
const about = (n) => `≈\u00a0${money(Math.round(n / 100) * 100)}`;
const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);
/** A room in somebody's flat is 0 rooms, so `if (rooms)` is wrong everywhere. */
const ROOM = 0;
const roomName = (n) => (n >= 4 ? '4+' : String(n));

function plural(n, one, few, many) {
  if (n % 10 === 1 && n % 100 !== 11) return `${digits(n)} ${one}`;
  if (n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 12 || n % 100 > 14)) return `${digits(n)} ${few}`;
  return `${digits(n)} ${many}`;
}
/** The count in the words of the filter: with a room in it not every result is a flat. */
const flats = (n, rooms) => plural(n, ...(!rooms.includes(ROOM) ? ['квартира', 'квартири', 'квартир']
  : rooms.length === 1 ? ['кімната', 'кімнати', 'кімнат'] : ['варіант', 'варіанти', 'варіантів']));
const flatsShown = (n, rooms) => flats(n, rooms).replace(/а$/, 'у');
const months = (n) => plural(Number(n), 'місяць', 'місяці', 'місяців');

/** An address from a listing is used only when it is a plain https one. */
function https(raw) {
  try {
    const url = new URL(raw);
    return url.protocol === 'https:' ? url : null;
  } catch { return null; }
}

/** OLX resizes pictures on request, a full one weighs three times more than a card needs. */
function photoUrl(raw, size) {
  const url = https(raw)?.href;
  return url && /\.olxcdn\.com/.test(url) ? url.replace(/;s=\d+x\d+/, `;s=${size}x${size}`) : url;
}

// ---------------------------------------------------------------- Telegram

const since = (version) => Boolean(tg?.isVersionAtLeast?.(version));

function haptic(kind = 'select') {
  if (!since('6.1')) return;
  if (kind === 'select') tg.HapticFeedback?.selectionChanged();
  else if (kind === 'tap') tg.HapticFeedback?.impactOccurred('light');
  else tg.HapticFeedback?.notificationOccurred(kind);
}

function openLink(raw) {
  const url = https(raw);
  if (!url) return;
  if (tg?.openLink) tg.openLink(url.href);
  else window.open(url.href, '_blank', 'noopener');
}

const nativeBack = since('6.1') && tg.platform !== 'unknown' ? tg.BackButton : null;
const darkSystem = matchMedia('(prefers-color-scheme: dark)');
const themed = () => Object.keys(tg?.themeParams ?? {}).length > 0;
const isDark = () => document.documentElement.dataset.theme === 'dark';

function applyTheme() {
  const dark = themed() ? tg.colorScheme === 'dark' : darkSystem.matches;
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  document.body.classList.toggle('fullscreen', Boolean(tg?.isFullscreen));
  if (since('6.1') && themed()) {
    tg.setHeaderColor('bg_color');
    tg.setBackgroundColor('bg_color');
    if (since('7.10')) tg.setBottomBarColor('bg_color');
  }
}

/** The position from Telegram where it can give one, otherwise from the browser. */
async function whereAmI() {
  const manager = since('8.0') && tg.platform !== 'unknown' ? tg.LocationManager : null;
  if (manager) {
    // A client that never answers must not leave the button waiting forever
    const ready = manager.isInited || await Promise.race([
      new Promise((resolve) => manager.init(() => resolve(true))),
      new Promise((resolve) => setTimeout(resolve, 1500, false)),
    ]);
    if (ready && manager.isLocationAvailable) {
      const spot = await new Promise((resolve) => manager.getLocation(resolve));
      if (!spot) throw new Error('denied');
      return { lat: spot.latitude, lon: spot.longitude };
    }
  }
  return new Promise((resolve, reject) => {
    if (!navigator.geolocation) return reject(new Error('missing'));
    navigator.geolocation.getCurrentPosition(
      ({ coords }) => resolve({ lat: coords.latitude, lon: coords.longitude }),
      reject, { enableHighAccuracy: true, timeout: 12000, maximumAge: 60000 });
  });
}

// ---------------------------------------------------------------- server

class ApiError extends Error {
  constructor(status) { super(`HTTP ${status}`); this.status = status; }
}

// Opening a listing may take the server 35 seconds: it asks the site, then the router
const PATIENCE = 40_000;

async function api(path, { body, stop = new AbortController() } = {}) {
  const timer = setTimeout(() => stop.abort(), PATIENCE);
  try {
    const response = await fetch(`/api${path}`, {
      method: body === undefined ? 'GET' : 'POST',
      headers: { Authorization: `tma ${tg?.initData ?? ''}`, ...(body !== undefined && { 'Content-Type': 'application/json' }) },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: stop.signal,
    });
    if (!response.ok) throw new ApiError(response.status);
    return await response.json();
  } finally { clearTimeout(timer); }
}

/** The address holds the launch data, but the script of Telegram that reads it did not come. */
const torn = !tg && location.hash.includes('tgWebAppData=');

function explain(error) {
  if (error.status === 401 && torn) return ['Застосунок завантажився не повністю', 'Перевір інтернет і спробуй ще раз.'];
  if (error.status === 401) {
    return tg?.initData ? ['Сесія застаріла', 'Закрий застосунок і відкрий його з чату з ботом ще раз.']
      : ['Відкрий застосунок у Telegram', 'Він працює з чату з ботом, бо звідти бере твої фільтри.'];
  }
  if (error.status === 403) return ['Усі місця зайняті', 'Бот поки що невеликий. Спробуй, будь ласка, пізніше.'];
  if (error.status === 429) return ['Забагато запитів', 'Зачекай хвилину й спробуй ще раз.'];
  if (error.status) return ['Щось зламалося на сервері', 'Спробуй ще раз за хвилину.'];
  return ['Немає зв\'язку', 'Перевір інтернет і спробуй ще раз.'];
}

/** Only a new launch brings fresh data from Telegram. */
const expired = (error) => error.status === 401 && Boolean(tg?.initData);

function errorState(error, retry) {
  const [title, text] = explain(error);
  const hopeless = (error.status === 401 && !torn) || error.status === 403;
  return h('div', { class: 'state', role: 'alert' }, h('h2', {}, title), h('p', { class: 'muted' }, text),
    expired(error) && button('Закрити застосунок', () => tg.close()),
    !hopeless && button('Спробувати ще раз', retry));
}

const remember = (ad) => {
  const same = Object.assign(known.get(ad.id) ?? {}, ad);
  known.set(ad.id, same);
  return same;
};

// ---------------------------------------------------------------- messages over the page

let toastTimer;
function toast(text, action, run) {
  const box = $('#toast');
  clearTimeout(toastTimer);
  box.replaceChildren(h('span', {}, text), action ? button(action, () => { box.hidden = true; run(); }, '') : '');
  box.hidden = false;
  toastTimer = setTimeout(() => { box.hidden = true; }, Math.max(action ? 6000 : 3000, text.length * 70));
}

/** An action has not worked, and the page is as it was before it. */
function fail(error) {
  if (expired(error)) toast('Сесія застаріла. Закрий застосунок і відкрий ще раз.', 'Закрити', () => tg.close());
  else toast(error.status === 429 ? explain(error).join('. ') : explain(error)[0]);
}

const sheet = $('#sheet');
function openSheet(title, ...content) {
  sheet.replaceChildren(h('h2', { id: 'sheet-title' }, title), h('div', {}, ...content));
  sheet.showModal();
  syncBack();
}
sheet.addEventListener('click', (event) => { if (event.target === sheet) sheet.close(); });
sheet.addEventListener('close', () => syncBack());

// ---------------------------------------------------------------- moving between screens

const TABS = ['feed', 'map', 'saved', 'filters'];
const enter = {};              // screen -> what to do when it opens
const scrolled = {};
let route = { view: 'start' };

/** What the address asks for. Telegram adds its own part to it in three different ways:
 *  "#tgWebAppData=", "#filters?tgWebAppData=" and "#ad=olx:1&tgWebAppData=". The address
 *  itself is never changed: the current screen lives in history.state and survives a reload. */
function fromAddress() {
  const own = location.hash.slice(1).split(/[?&]?tgWebApp/)[0];
  const id = own.match(/^ad=(.+)$/)?.[1];
  if (id) {
    try { return { view: 'ad', id: decodeURIComponent(id) }; } catch { return { view: 'feed' }; }
  }
  return { view: TABS.includes(own) ? own : 'feed' };
}

function show(next) {
  // Without rooms and a budget there is nothing to search by
  if (!me.ready && next.view !== 'ad') next = { view: 'filters' };
  const old = $(`#${route.view} .scroll`);
  if (old) scrolled[route.view] = old.scrollTop;
  if (route.view === 'filters' && next.view !== 'filters' && me.ready && (!sameFilters() || placePart.open())) {
    toast('Зміни у фільтрах не збережено', 'Зберегти', saveFilters);
  }
  const from = route;
  route = next;
  document.body.dataset.view = next.view;
  for (const section of document.querySelectorAll('main > section')) section.hidden = section.id !== next.view;
  for (const tab of document.querySelectorAll('nav button')) {
    if (tab.dataset.tab === next.view) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  }
  const box = $(`#${next.view} .scroll`);
  if (box) box.scrollTop = next.view === 'ad' ? 0 : scrolled[next.view] ?? 0;
  enter[next.view]?.(next, from);
  // The focus went away with the old screen: back from a listing it returns to the card
  if (!$('#tabs').contains(document.activeElement)) {
    const card = from.view === 'ad' && $(`#${next.view} [data-open="${CSS.escape(from.id)}"]`);
    (card || $(`#${next.view} .scroll`))?.focus({ preventScroll: true });
  }
  syncBack();
}

function openTab(view) {
  if (view === route.view) { $(`#${view} .scroll`)?.scrollTo({ top: 0 }); return; }
  history.replaceState({ view }, '');
  show({ view });
}

function openAd(id) {
  haptic('tap');
  history.pushState({ view: 'ad', id }, '');
  show({ view: 'ad', id });
}

let left = -Infinity;
/** The history answers later, and a second press before that would leave the app. */
function leaveAd() {
  if (route.view !== 'ad' || performance.now() - left < 500) return;
  left = performance.now();
  history.back();
}

function goBack() {
  if (sheet.open) sheet.close();
  else if ($('.gallery.full')) $('.gallery.full').classList.remove('full');
  else leaveAd();
}

function syncBack() {
  if (!nativeBack) return;
  if (sheet.open || route.view === 'ad') nativeBack.show();
  else nativeBack.hide();
}

// ---------------------------------------------------------------- words about a listing

const place = () => (me.prefs.place_lat != null ? me.prefs.place_name : null);

/** house, street or district; `none` when the listing has no point at all. */
const precision = (ad) => (ad.lat == null ? 'none' : ad.precision);

function facts(ad) {
  const rooms = ad.rooms === ROOM ? 'Кімната' : ad.rooms && plural(ad.rooms, 'кімната', 'кімнати', 'кімнат');
  const floor = ad.floor && ad.total_floors ? `${ad.floor}/${ad.total_floors} поверх` : null;
  return [rooms, ad.area && `${String(ad.area).replace('.', ',')} м²`, floor].filter(Boolean).join(' · ');
}

/** Some sites give a neighbourhood ("Центр", "Сихів") where others give a district. */
const area = (ad) => (me.districts.includes(ad.district) ? `${ad.district} район` : ad.district);

function address(ad) {
  return [ad.address, area(ad)].filter(Boolean).join(', ') || 'Адреси немає';
}

/** The monthly total. The list sends no fee and utilities fields, the reasons tell the same. */
function costLine(ad) {
  const shared = ad.payers > 1;
  if (!ad.cost || (!shared && Math.round(ad.cost) <= ad.price)) return null;
  const parts = [];
  if (!ad.pro.includes('комуналка входить у ціну')) parts.push('комуналкою');
  if (ad.con.some((reason) => reason.startsWith('комісія ')) || (!ad.owner && !ad.pro.includes('без комісії'))) parts.push('комісією');
  return `≈\u00a0${money(ad.cost)}${shared ? ' з людини' : ''}${parts.length ? `${shared ? ',' : ''} з ${parts.join(' й ')}` : ''}`;
}

/** The way on foot, never more certain than the address is. */
function walkLine(ad, long = false) {
  if (!place()) return null;
  const to = long ? ` до «${place()}»` : '';
  if (ad.walk == null) return `Час пішки невідомий: ${ad.address ? 'адресу не знайдено на мапі' : 'адреси немає'}`;
  if (precision(ad) === 'district') return `Адреси немає, від центру району ~${ad.walk} хв${to}`;
  const sure = precision(ad) === 'house' && ad.walk_exact;
  return `${sure ? '' : '~'}${ad.walk} хв пішки${to}`;
}

const isDeal = (ad) => ad.market && ad.market.percent <= -15;
// The server compares the price of a square metre too, and then a low price is a warning, not a win
const isOdd = (ad) => Boolean(ad.risk?.includes('ціна'));
const dealLine = (ad) => (isDeal(ad) ? h('p', { class: isOdd(ad) ? 'deal odd' : 'deal' }, `На ${-ad.market.percent}% дешевше за схожі`) : null);
const otherPros = (ad) => ad.pro.filter((reason) => !(isDeal(ad) && reason.includes('дешевше за схожі')));

function siteName(ad) {
  // The sources are sorted by name, so the first one may not be the site behind the link
  const host = https(ad.url)?.hostname ?? '';
  if (/(^|\.)olx\.ua$/.test(host)) return 'OLX';
  if (/(^|\.)ria\.com$/.test(host)) return 'DIM.RIA';
  if (/(^|\.)lun\.ua$/.test(host)) return 'ЛУН';
  if (/(^|\.)real-estate\.lviv\.ua$/.test(host)) return 'Real Estate Lviv';
  return host.replace(/^www\./, '') || ad.sources[0];
}

function reasonList(ad, limit = Infinity) {
  const line = (cls, name) => (text) => h('li', { class: cls }, icon(name, 'icon s'), h('span', {}, capital(text)));
  const items = [
    ...(ad.risk && limit < Infinity ? [line('risk', 'i-alert')(`${ad.risk_title}: ${ad.risk}`)] : []),
    ...otherPros(ad).slice(0, limit).map(line('pro', 'i-check')),
    ...ad.con.slice(0, limit).map(line('con', 'i-alert')),
  ];
  return items.length ? h('ul', { class: 'reasons' }, items) : null;
}

// ---------------------------------------------------------------- reactions

function likeButton(ad, cls = 'tap') {
  return h('button', {
    type: 'button', class: cls, 'data-like': ad.id, 'aria-pressed': String(Boolean(ad.liked)),
    'aria-label': 'В обране', onclick: () => toggleLike(ad),
  }, icon('i-heart'));
}

const reacting = new Map();    // id -> the last request about it
/** One request at a time for a listing: quick taps must reach the server in their order. */
function react(id, kind) {
  const send = () => api(`/ads/${encodeURIComponent(id)}/react`, { body: { kind } });
  const sent = (reacting.get(id) ?? Promise.resolve()).then(send, send);
  reacting.set(id, sent);
  return sent;
}

function setLiked(ad, liked) {
  if (ad.liked !== liked) me.saved = Math.max(0, me.saved + (liked ? 1 : -1));
  ad.liked = liked;
  for (const el of document.querySelectorAll('[data-like]')) {
    if (el.dataset.like === ad.id) el.setAttribute('aria-pressed', String(liked));
  }
  lists.saved.stale = true;
  drawBadge();
}

async function toggleLike(ad) {
  const liked = !ad.liked;
  haptic('tap');
  setLiked(ad, liked);
  try { await react(ad.id, liked ? 'like' : null); } catch (error) {
    setLiked(ad, !liked);
    fail(error);
  }
}

function drawBadge() {
  const badge = $('#saved-count');
  badge.hidden = !me.saved;
  badge.textContent = me.saved > 99 ? '99+' : me.saved;
  badge.setAttribute('aria-label', `${me.saved} в обраному`);
}

/** Take a listing away from every screen, with a way back. */
function dismiss(ad, kind, text) {
  const before = ad.liked ? 'like' : null;
  haptic('tap');
  const undo = [lists.feed, lists.saved].map((list) => list.remove(ad.id));
  if (ad.liked) setLiked(ad, false);
  lists.hidden.stale = true;
  mapScreen.remove(ad.id);
  const restore = () => {
    undo.forEach((put) => put());
    lists.hidden.remove(ad.id);
    if (before) setLiked(ad, true);
    lists.hidden.stale = mapScreen.stale = true;
    if (route.view === 'map') mapScreen.open();
  };
  const sent = react(ad.id, kind);
  sent.catch((error) => { restore(); fail(error); });
  toast(text, 'Повернути', async () => {
    try { await sent; await react(ad.id, before); restore(); } catch (error) { fail(error); }
  });
}

let hiddenAt = -Infinity;
const hideButton = (ad) => h('button', {
  type: 'button', class: 'tap', 'aria-label': 'Сховати', onclick: () => {
    // The next card comes up under the finger, and a double tap must not hide it too
    if (performance.now() - hiddenAt < 500) return;
    hiddenAt = performance.now();
    dismiss(ad, 'hide', 'Сховано');
  },
}, icon('i-hide'));

// ---------------------------------------------------------------- lists

function photoBox(ad, size) {
  const none = (text) => h('div', { class: 'nophoto' }, icon('i-nophoto'), text);
  const src = photoUrl(ad.photo, size);
  if (!src) return none('Без фото');
  const box = h('div', { class: 'photo' },
    h('img', { src, alt: '', loading: 'lazy', decoding: 'async', onerror: () => box.replaceWith(none('Фото не завантажилось')) }),
    ad.photos_count > 1 && h('span', { class: 'count' }, `${ad.photos_count} фото`));
  return box;
}

const priceButton = (ad) => h('h2', { class: 'price' }, h('button', {
  type: 'button', 'data-open': ad.id, onclick: () => openAd(ad.id), 'aria-label': [money(ad.price), facts(ad), address(ad)].filter(Boolean).join(', '),
}, money(ad.price)));

function card(ad, actions) {
  return h('article', { class: 'card' }, photoBox(ad, 720),
    h('div', { class: 'top' },
      h('div', {}, priceButton(ad), dealLine(ad), costLine(ad) && h('p', { class: 'muted small' }, costLine(ad))),
      actions(ad)),
    h('div', { class: 'lines' },
      ad.gone && h('p', { class: 'gone' }, 'Оголошення зняли'),
      h('p', {}, facts(ad)), h('p', {}, address(ad)),
      walkLine(ad) && h('p', {}, walkLine(ad)),
      ad.viewed && h('p', { class: 'muted small' }, 'Переглянуто')),
    reasonList(ad, 2));
}

const ghosts = (n) => Array.from({ length: n }, () => h('div', { class: 'ghost', 'aria-hidden': 'true' }, h('i'), h('i'), h('i'), h('i')));

/** An endless list. `query` gives the parameters, `inPlace` tells which loaded items the
 *  server still counts: hidden and just viewed ones shift the offset of the next page. */
class List {
  constructor({ query, inPlace = () => true, actions, empty, onTotal }) {
    Object.assign(this, { query, inPlace, actions, empty, onTotal });
    this.box = h('div');
    this.tail = h('div');
    this.root = h('div', {}, this.box, this.tail);
    this.stale = true;
  }

  refresh() {
    this.stale = false;
    this.run = Symbol('run');
    this.rows = new Map();
    this.loading = this.done = false;
    this.shift = 0;
    this.box.replaceChildren();
    this.root.closest('.scroll').scrollTop = 0;
    return this.load();
  }

  async load() {
    if (this.loading || this.done) return;
    const { run } = this;
    this.loading = true;
    this.watch?.disconnect();
    this.tail.replaceChildren(...ghosts(this.rows.size ? 1 : 3));
    try {
      const offset = this.shift + [...this.rows.keys()].filter((id) => this.inPlace(known.get(id))).length;
      const page = await api(`/ads?${new URLSearchParams({ ...this.query(), offset })}`);
      if (run !== this.run) return;
      for (const item of page.items) {
        const ad = remember(item);
        // New flats at the top push the known ones onto the next page
        if (this.rows.has(ad.id)) { this.shift += 1; continue; }
        this.rows.set(ad.id, card(ad, this.actions));
        this.box.append(this.rows.get(ad.id));
      }
      this.total = page.total;
      this.done = !page.items.length || offset + page.items.length >= page.total;
      this.loading = false;
      this.settle();
    } catch (error) {
      if (run !== this.run) return;
      this.loading = false;
      this.tail.replaceChildren(errorState(error, () => this.load()));
    }
  }

  /** What stands under the last row: the trigger of the next page, or the empty state. */
  settle() {
    this.onTotal?.(this.total);
    this.tail.replaceChildren();
    if (!this.done) {
      const mark = h('div', { style: 'height:1px' });
      this.tail.append(mark);
      this.watch?.disconnect();
      // The margin works only for the box that scrolls, not for the window around it
      this.watch = new IntersectionObserver((seen) => { if (seen.some((s) => s.isIntersecting)) this.load(); },
        { root: this.root.closest('.scroll'), rootMargin: '800px' });
      this.watch.observe(mark);
    } else if (!this.rows.size) this.tail.append(this.empty());
  }

  /** An opened listing comes back with news: it is seen, may be gone, and its way is routed.
   *  The row itself stays, because an undo may hold on to it. */
  redraw(ad) {
    this.rows?.get(ad.id)?.replaceChildren(...card(ad, this.actions).childNodes);
  }

  remove(id) {
    const row = this.rows?.get(id);
    if (!row) return () => {};
    const { run } = this;
    const next = row.nextSibling;
    const focused = row.contains(document.activeElement);
    row.remove();
    if (focused && next) $('.price button', next).focus({ preventScroll: true });
    this.rows.delete(id);
    this.total -= 1;
    if (!this.loading) this.settle();
    return () => {
      if (run !== this.run) return;
      this.rows.set(id, row);
      this.box.insertBefore(row, next?.parentNode === this.box ? next : null);
      this.total += 1;
      if (!this.loading) this.settle();
    };
  }
}

// ---------------------------------------------------------------- search

const feedQuery = { tab: 'all', sort: 'best' };

const bothActions = (ad) => [likeButton(ad), hideButton(ad)];
const lists = {
  feed: new List({
    query: () => feedQuery,
    inPlace: (ad) => !ad.gone && (feedQuery.tab !== 'new' || !ad.viewed),
    actions: bothActions,
    onTotal: (total) => { $('#total').textContent = flats(total, me.prefs.rooms); },
    empty: emptyFeed,
  }),
  saved: new List({
    query: () => ({ tab: 'saved' }),
    inPlace: (ad) => ad.liked,
    actions: (ad) => [likeButton(ad)],
    empty: () => h('div', { class: 'state' }, h('h2', {}, 'Тут буде збережене'),
      h('p', { class: 'muted' }, 'Натисни серце на оголошенні, щоб не загубити його. Якщо ціна впаде або оголошення знімуть, бот напише.'),
      button('До пошуку', () => openTab('feed'))),
  }),
  hidden: new List({
    query: () => ({ tab: 'hidden' }),
    actions: (ad) => [button('Повернути', async (event) => {
      event.target.disabled = true;
      try {
        await react(ad.id, null);
        lists.hidden.remove(ad.id);
        lists.feed.stale = mapScreen.stale = true;
      } catch (error) { event.target.disabled = false; fail(error); }
    }, 'link')],
    empty: () => h('p', { class: 'state muted' }, 'Нічого не сховано.'),
  }),
};

function segment(name, options, current, pick) {
  return h('div', { class: `chips cols-${options.length}`, role: 'radiogroup', 'aria-label': name },
    options.map(([value, text]) => {
      const input = h('input', { type: 'radio', name, onchange: () => { haptic(); pick(value); } });
      input.checked = value === current;
      return h('label', { class: 'chip' }, input, h('span', {}, text));
    }));
}

function buildFeed() {
  const reload = (patch) => { Object.assign(feedQuery, patch); lists.feed.refresh(); };
  const fresh = h('input', { type: 'checkbox', role: 'switch', id: 'only-new', onchange: () => { haptic(); reload({ tab: fresh.checked ? 'new' : 'all' }); } });
  $('#feed').append(scroller('Пошук', h('div', { class: 'page' },
    h('div', { class: 'head' }, icon('logo', 'logo'), h('h1', { id: 'total', 'aria-live': 'polite' }, 'Пошук'),
      h('label', { class: 'switch' }, h('span', {}, 'Лише нові'), fresh)),
    h('div', { class: 'tools' },
      segment('Сортування', [['best', 'Найкращі'], ['cheap', 'Дешевші'], ['fresh', 'Свіжі']], feedQuery.sort, (sort) => reload({ sort }))),
    lists.feed.root)));
}
enter.feed = () => { if (lists.feed.stale) lists.feed.refresh(); };

const promise = () => (me.state === 'paused' ? 'Сповіщення на паузі, увімкнути їх можна у фільтрах.' : 'Бот напише, щойно з\'явиться нове.');

function emptyFeed() {
  if (feedQuery.tab === 'new') {
    return h('div', { class: 'state' }, h('h2', {}, 'Нових немає'),
      h('p', { class: 'muted' }, `Усе, що підходить, уже переглянуто. ${promise()}`),
      button('Показати всі', () => $('#only-new').click()));
  }
  const options = h('div', { class: 'options' });
  suggest(options);
  return h('div', { class: 'state' }, h('h2', {}, 'Нічого не підходить'),
    h('p', { class: 'muted' }, promise()),
    options, button('Змінити фільтри', () => openTab('filters')));
}

/** Ways to loosen the filters: [label, patch] pairs, the mildest first inside each group. */
function looser(prefs) {
  const { price_max: max, max_walk: walk, rooms } = prefs;
  const round = (price) => Math.ceil(price / 500) * 500;
  const usual = Math.min(...rooms.map((n) => me.medians[n] ?? Infinity));
  const budgets = [max * 1.2, max * 1.5, usual].filter((price) => price > max && price < PRICE.most).sort((a, b) => a - b);
  const near = [1, 2, 3, 4].filter((n) => !rooms.includes(n) && (rooms.includes(n - 1) || rooms.includes(n + 1)));
  const strict = ['pets', 'owner_only', 'no_fee', 'power', 'separate'];
  return [
    budgets.map((price) => [`Бюджет до ${money(round(price))}`, { price_max: round(price) }]),
    prefs.price_min ? [['Без нижньої межі ціни', { price_min: null }]] : [],
    walk ? [...[25, 40, 60].filter((n) => n > walk).map((n) => [`Іти до ${n} хв`, { max_walk: n }]), ['Іти скільки завгодно', { max_walk: null }]] : [],
    prefs.districts.length ? [['Усі райони', { districts: [] }]] : [],
    strict.some((key) => prefs[key]) ? [['Без додаткових умов', Object.fromEntries(strict.map((key) => [key, false]))]] : [],
    rooms.includes(1) && !rooms.includes(ROOM) ? [['Ще й окремі кімнати', { rooms: [ROOM, ...rooms] }]] : [],
    near.length ? [[`Ще й ${near.map(roomName).join(' та ')}-кімнатні`, { rooms: [...rooms, ...near].sort() }]] : [],
  ];
}

/** Buttons with a real count behind each of them. Changes that give nothing are not offered. */
async function suggest(box) {
  const mildest = async (group) => {
    for (const [label, patch] of group) {
      const prefs = { ...me.prefs, ...patch };
      const { count } = await api('/count', { body: prefs });
      if (count) return { label, prefs, count };
    }
    return null;
  };
  const tries = await Promise.allSettled(looser(me.prefs).map(mildest));
  const useful = tries.map((t) => t.value).filter(Boolean).sort((a, b) => b.count - a.count).slice(0, 4);
  if (!useful.length) return;
  box.replaceChildren(h('p', {}, 'Що можна послабити:'), ...useful.map(({ label, prefs, count }) => h('button', {
    type: 'button', class: 'btn stack', onclick: () => { draft = structuredClone(prefs); syncForm(); sendFilters(); },
  }, h('span', {}, label), h('span', { class: 'muted' }, flats(count, prefs.rooms)))));
}

// ---------------------------------------------------------------- saved

function buildSaved() {
  const body = h('div', {}, lists.saved.root);
  const pick = (name) => { body.replaceChildren(lists[name].root); lists[name].refresh(); buildSaved.shown = name; };
  buildSaved.shown = 'saved';
  $('#saved').append(scroller('Обране', h('div', { class: 'page' },
    h('div', { class: 'head' }, h('h1', {}, 'Обране')),
    h('div', { class: 'tools' }, segment('Список', [['saved', 'Збережені'], ['hidden', 'Сховані']], 'saved', pick)), body)));
}
enter.saved = (_, from) => {
  const list = lists[buildSaved.shown];
  // Back from a listing the row stays as it was, with an empty heart that can be filled again
  if (list.stale && !(from.view === 'ad' && list.rows)) list.refresh();
};

// ---------------------------------------------------------------- filters

const PEOPLE = { solo: 1, couple: 2, family: 3, friends: 2 };
const PRICE = { step: 500, top: 60000, least: 1000, most: 500000 };
const SWITCHES = [['pets', 'Є тварина'], ['no_fee', 'Без комісії'], ['owner_only', 'Лише від власника'],
  ['power', 'Є резервне живлення'], ['separate', 'Роздільні кімнати']];

const syncs = [];              // every control repaints itself from the draft
const syncForm = () => syncs.forEach((sync) => sync());
const sameFilters = () => JSON.stringify(draft) === JSON.stringify(me.prefs);

function change(patch) {
  Object.assign(draft, patch);
  syncForm();
  recount();
}

function chips({ name, label, many, options, on, pick, cols }) {
  return h('div', { class: `chips cols-${cols}`, role: label && 'radiogroup', 'aria-label': label }, options.map(([value, text, full]) => {
    const input = h('input', { type: many ? 'checkbox' : 'radio', name, onchange: () => { haptic(); pick(value); } });
    syncs.push(() => { input.checked = on(value); });
    return h('label', { class: full ? 'chip full' : 'chip' }, input, h('span', {}, text));
  }));
}

function toggle(label, on, flip) {
  const input = h('input', { type: 'checkbox', role: 'switch', onchange: () => { haptic(); flip(input.checked, input); } });
  syncs.push(() => { input.checked = on(); });
  return h('label', { class: 'switch' }, h('span', {}, label), input);
}

const flipped = (list, value) => (list.includes(value) ? list.filter((v) => v !== value) : [...list, value].sort());
const part = (title, ...content) => h('fieldset', {}, h('legend', {}, title), ...content);
const when = (test, el) => { syncs.push(() => { el.hidden = !test(); }); return el; };
const live = (text) => { const el = h('p', { class: 'hint below' }); syncs.push(() => { el.textContent = text(); }); return el; };

function budgetPart() {
  const range = (label, name) => h('input', { type: 'range', name, min: 0, max: PRICE.top, step: PRICE.step, 'aria-label': label });
  const low = range('Ціна від', 'price-low'), high = range('Ціна до', 'price-high');
  const box = h('div', { class: 'range' }, h('i'), low, high);
  low.addEventListener('input', () => {
    const value = Math.min(+low.value, +high.value - PRICE.step);
    change({ price_min: value > 0 ? value : null });
  });
  high.addEventListener('input', () => change({ price_max: Math.max(+high.value, +low.value + PRICE.step, PRICE.least) }));

  const field = (key, placeholder) => {
    const input = h('input', { class: 'field', name: key, inputmode: 'numeric', autocomplete: 'off', enterkeyhint: 'done', placeholder });
    input.addEventListener('input', () => {
      const value = Math.min(PRICE.most, Number(input.value.replace(/\D/g, '')));
      // A number that is still being typed ("17" on the way to "17500") is not a budget yet
      change({ [key]: value >= (key === 'price_max' ? PRICE.least : 1) ? value : null });
    });
    input.addEventListener('change', () => {
      if (draft.price_min && draft.price_max && draft.price_min > draft.price_max) {
        change({ price_min: draft.price_max, price_max: draft.price_min });
      }
      input.value = draft[key] ? digits(draft[key]) : '';
    });
    input.addEventListener('keydown', (event) => { if (event.key === 'Enter') input.blur(); });
    syncs.push(() => { if (document.activeElement !== input) input.value = draft[key] ? digits(draft[key]) : ''; });
    return input;
  };
  syncs.push(() => {
    low.value = draft.price_min ?? 0;
    high.value = draft.price_max ?? PRICE.top;
    // The thumb that is alone at the far end must stay reachable
    low.style.zIndex = +low.value > PRICE.top / 2 ? 1 : 0;
    box.style.setProperty('--from', low.value / PRICE.top);
    box.style.setProperty('--to', high.value / PRICE.top);
    low.setAttribute('aria-valuetext', draft.price_min ? money(draft.price_min) : 'без нижньої межі');
    high.setAttribute('aria-valuetext', draft.price_max ? money(draft.price_max) : 'не вказано');
  });
  return part('Бюджет на місяць',
    h('p', { class: 'hint' }, 'За всю квартиру або кімнату, без комуналки.'),
    box,
    h('div', { class: 'money' }, h('label', {}, 'від', field('price_min', 'будь-яка')), h('label', {}, 'до', field('price_max', 'вкажи'))),
    live(() => {
      const rates = draft.rooms.filter((n) => me.medians[n]).map((n) => `${n === ROOM ? 'кімната' : `${roomName(n)}\u2011кімн.`}\u00a0${about(me.medians[n])}`);
      return rates.length ? `Середина ринку: ${rates.join(', ')}` : 'Обери кімнати, і тут буде середина ринку для них.';
    }));
}

function placePart() {
  const preset = () => me.places.find((p) => p.name === draft.place_name && p.lat === draft.place_lat && p.lon === draft.place_lon);
  const setPlace = (p) => change(p ? {
    place_name: p.name, place_lat: p.lat, place_lon: p.lon, max_walk: draft.max_walk ?? 40,
  } : { place_name: null, place_lat: null, place_lon: null, max_walk: null });

  const options = chips({
    name: 'place', cols: 2, options: [...me.places.map((p) => [p.name, p.name]), ['', 'Не важливо, увесь Львів', true]],
    on: (name) => (name ? preset()?.name === name : draft.place_lat == null),
    pick: (name) => { input.value = ''; say(''); setPlace(me.places.find((p) => p.name === name)); },
  });
  const own = h('span');
  const ownChip = h('label', { class: 'chip full' }, h('input', { type: 'radio', name: 'place' }), own);
  syncs.push(() => {
    ownChip.hidden = draft.place_lat == null || Boolean(preset());
    ownChip.firstChild.checked = !ownChip.hidden;
    own.textContent = draft.place_name ?? '';
  });
  options.prepend(ownChip);

  const status = h('p', { class: 'hint below', role: 'status' });
  const mini = h('div', { class: 'mini' });
  const name = h('p');
  let candidate = null;
  const found = h('div', { class: 'found', tabindex: '-1', role: 'group', 'aria-label': 'Знайдене місце', hidden: true }, mini, h('div', {}, name, h('div', { class: 'row' },
    button('Так, сюди', () => { haptic('success'); input.value = ''; say(''); setPlace(candidate); }, 'btn main wide'),
    button('Ні', () => { say('Уточни адресу: вулиця й номер будинку. Або лиши поле порожнім.'); input.focus(); }, 'btn'))));
  /** The words next to the field, in place of the offer. */
  const say = (text) => { found.hidden = true; status.textContent = text; };
  const offer = (p) => {
    candidate = p;
    status.textContent = '';
    name.textContent = p.name;
    found.hidden = false;
    pointMap(mini, { lat: p.lat, lon: p.lon, precision: 'house' });
    found.scrollIntoView({ block: 'nearest' });
  };

  const input = h('input', { class: 'field', name: 'address', type: 'text', enterkeyhint: 'search', autocomplete: 'off', maxlength: 120, placeholder: 'Наукова, 7', 'aria-label': 'Своя адреса' });
  const typed = () => input.value.trim();
  // The offer and the words were about the old text
  input.addEventListener('input', () => say(''));

  const without = 'Або очисти поле, щоб шукати без цього місця.';
  let asked = null;              // the search on its way: its text and its end
  /** Offers the place with the typed address. Pressed again, it waits for the same answer. */
  const find = () => {
    const q = typed();
    if (q.length < 3) { say(`Напиши вулицю й номер будинку. ${q && without}`); return null; }
    if (asked?.q === q) return asked.end;
    say('Шукаю на мапі…');
    const run = asked = { q };
    // The answer is of no use when the text has changed meanwhile
    const settle = (show) => { if (asked === run) { asked = null; if (typed() === q) show(); } };
    run.end = api(`/place?${new URLSearchParams({ q })}`).then(
      (p) => settle(() => offer(p)),
      (error) => settle(() => say(`${error.status === 404 ? 'Такої адреси у Львові не знайшлося. Спробуй інакше, наприклад «Наукова, 7».' : explain(error).join('. ')} ${without}`)));
    return run.end;
  };
  const search = h('form', { class: 'row below' }, input, h('button', { type: 'submit', class: 'btn' }, 'Знайти'));
  search.addEventListener('submit', (event) => { event.preventDefault(); input.blur(); find(); });

  /** Before saving: a place that is typed or offered, but not chosen. */
  placePart.open = () => Boolean(typed()) || !found.hidden;
  placePart.settle = async () => {
    if (found.hidden) {
      const end = find();
      status.scrollIntoView({ block: 'center' });
      await end;
    }
    if (found.hidden) return;
    status.textContent = 'Фільтри ще не збережено. Це те місце?';
    found.scrollIntoView({ block: 'center' });
    found.focus({ preventScroll: true });
  };

  const mine = h('button', { type: 'button', class: 'btn full below' }, icon('i-locate', 'icon s'), 'Моє місце зараз');
  mine.addEventListener('click', async () => {
    mine.disabled = true;
    say('Визначаю місце…');
    try {
      const spot = await whereAmI();
      const nearby = Math.abs(spot.lat - 49.84) < 0.35 && Math.abs(spot.lon - 24.03) < 0.5;
      if (nearby) offer({ name: 'Моє місце', ...spot });
      else say('Зараз це далеко від Львова. Напиши адресу, куди ходитимеш.');
    } catch { say('Не вдалося дізнатися місце. Дозволь доступ до геолокації або напиши адресу.'); }
    mine.disabled = false;
  });
  return part('Куди ходитимеш найчастіше', h('p', { class: 'hint' }, 'Робота чи навчання: у кожному оголошенні буде час дороги.'),
    options, search, mine, status, found);
}

function buildFilters() {
  const apply = h('button', { type: 'button', class: 'btn main wide', id: 'apply', 'aria-live': 'polite', onclick: saveFilters });
  const more = when(() => draft.household === 'friends', h('div', {}, h('p', { class: 'hint', style: 'margin-top:12px' }, 'Скільки вас буде?'),
    chips({ name: 'people', label: 'Скільки вас буде', cols: 4, options: [2, 3, 4, 5].map((n) => [n, String(n)]), on: (n) => draft.people === n, pick: (people) => change({ people }) })));

  const setState = async (body, words, control) => {
    control.disabled = true;
    try {
      me.state = (await api('/state', { body })).state;
      toast(words);
    } catch (error) { fail(error); }
    control.disabled = false;
    syncForm();
  };
  const pause = toggle('Пауза, нічого не надсилати', () => me.state === 'paused', (paused, input) => setState(
    { state: paused ? 'paused' : 'active' },
    paused ? 'Бот нічого не надсилатиме, доки не знімеш паузу.' : 'Сповіщення знову приходитимуть.', input));
  // It silences the bot for good, so one stray tap must not be enough
  const settled = button('Житло знайдено', () => openSheet('Житло знайдено?',
    h('p', {}, 'Бот перестане писати про нові оголошення. Фільтри й обране збережуться.'),
    button('Так, вимкнути сповіщення', () => {
      sheet.close();
      setState({ state: 'paused', found: true }, 'Вітаю з новим житлом. Сповіщення вимкнено, повернути їх можна тут само.', settled);
    }, 'btn main'),
    button('Ні, шукаю далі', () => sheet.close())), 'btn full below');

  $('#filters').append(
    scroller('Фільтри', h('div', { class: 'page' },
      when(() => !me.ready, h('div', { class: 'welcome' }, icon('logo', 'logo big'),
        h('div', {}, h('h1', {}, 'Знайдімо тобі квартиру'),
          h('p', { class: 'muted' }, 'Шукаю оренду у Львові на OLX, ЛУН і DIM.RIA. Досить обрати кімнати й бюджет, решта за бажанням.')))),
      when(() => me.ready, h('div', { class: 'head' }, h('h1', {}, 'Фільтри'))),

      part('Хто житиме',
        chips({
          name: 'household', cols: 2, options: [['solo', 'Я сам / сама'], ['couple', 'Пара'], ['family', 'Сім\'я з дітьми'], ['friends', 'Друзі']],
          on: (kind) => draft.household === kind,
          // Friends live one per room, so walk-through rooms do not work for them
          pick: (kind) => change({ household: kind, people: PEOPLE[kind], separate: kind === 'friends' }),
        }), more),

      part('Скільки кімнат', h('p', { class: 'hint' }, 'Можна обрати кілька. «Кімната» це кімната в квартирі, де живе ще хтось, або в гуртожитку.'),
        chips({
          name: 'rooms', many: true, cols: 4, options: [[ROOM, 'Кімната', true], ...[1, 2, 3, 4].map((n) => [n, roomName(n)])],
          on: (n) => draft.rooms.includes(n), pick: (n) => change({ rooms: flipped(draft.rooms, n) }),
        })),

      budgetPart(),
      placePart(),

      when(() => draft.place_lat != null, part('Скільки йти пішки', h('p', { class: 'hint' }, '25 хв це приблизно 2 км.'),
        chips({
          name: 'walk', cols: 4, options: [...[15, 25, 40, 60].map((n) => [n, `${n} хв`]), [null, 'Без обмежень', true]],
          on: (n) => draft.max_walk === n, pick: (max_walk) => change({ max_walk }),
        }))),

      part('Райони', chips({
        name: 'districts', many: true, cols: 2, options: [[null, 'Усі райони', true], ...me.districts.map((d) => [d, d])],
        on: (d) => (d ? draft.districts.includes(d) : !draft.districts.length),
        pick: (d) => change({ districts: d ? flipped(draft.districts, d) : [] }),
      })),

      part('Умови', h('p', { class: 'hint' }, 'Якщо в оголошенні про це не сказано, воно лишиться у списку з позначкою.'),
        ...SWITCHES.map(([key, label]) => {
          const row = toggle(label, () => draft[key], (on) => change({ [key]: on }));
          return key === 'separate' ? when(() => Math.max(1, ...draft.rooms) > 1, row) : row;
        })),

      part('Сповіщення', h('p', { class: 'hint' }, '«Хороші» відсіюють далекі, дорогі й сумнівні. У пошуку завжди видно всі.'),
        chips({ name: 'quality', label: 'Які надсилати', cols: 3, options: [['all', 'Усі'], ['good', 'Хороші'], ['top', 'Найкращі']], on: (q) => draft.quality === q, pick: (quality) => change({ quality }) }),
        chips({ name: 'schedule', label: 'Коли надсилати', cols: 2, options: [['instant', 'Одразу'], ['daily', 'Раз на день, о 19:00']], on: (s) => draft.schedule === s, pick: (schedule) => change({ schedule }) }),
        toggle('Тихо з 22 до 8', () => draft.quiet, (quiet) => change({ quiet })),
        when(() => me.ready, pause),
        when(() => me.ready && me.state !== 'paused', settled)))),
    h('div', { class: 'bar' }, h('div', {}, apply)));
  syncs.push(() => document.body.classList.toggle('new', !me.ready));
}
enter.filters = () => { syncForm(); recount(); };

function missing() {
  if (!draft.rooms.length && !draft.price_max) return 'Обери кімнати й бюджет';
  if (!draft.rooms.length) return 'Обери, скільки кімнат';
  if (!draft.price_max) return 'Вкажи бюджет «до»';
  return null;
}

let countTimer, countCall;
function recount() {
  const el = $('#apply');
  clearTimeout(countTimer);
  countCall?.abort();
  countCall = null;
  const lack = missing();
  el.disabled = Boolean(lack);
  if (lack) { el.textContent = lack; return; }
  if (!/^(Показати|Зберегти)/.test(el.textContent)) el.textContent = 'Показати оголошення';
  countTimer = setTimeout(async () => {
    const call = countCall = new AbortController();
    let count = null;
    try { ({ count } = await api('/count', { body: draft, stop: call })); } catch { /* the button works without a number */ }
    if (call !== countCall) return;
    el.textContent = count == null ? 'Показати оголошення' : count ? `Показати ${flatsShown(count, draft.rooms)}` : 'Зберегти, поки збігів немає';
  }, 300);
}

function saveFilters() {
  if (document.activeElement.matches('.field')) document.activeElement.blur();
  if (missing()) return;
  if (!placePart.open()) { sendFilters(); return; }
  if (route.view !== 'filters') openTab('filters');
  placePart.settle();
}

async function sendFilters() {
  const el = $('#apply');
  el.disabled = true;
  const sent = structuredClone(draft);
  try {
    await api('/prefs', { body: sent });
    me.prefs = sent;
    if (me.state !== 'paused') me.state = 'active';
    if (!me.ready) toast(`Фільтри збережено. ${promise()}`);
    me.ready = true;
    haptic('success');
    lists.feed.stale = lists.saved.stale = lists.hidden.stale = mapScreen.stale = true;
    syncForm();
    if (route.view === 'feed') lists.feed.refresh();
    else openTab('feed');
  } catch (error) { haptic('error'); fail(error); }
  el.disabled = false;
}

// ---------------------------------------------------------------- one listing

function fillAd(...content) {
  const screen = $('#ad');
  const focused = screen.contains(document.activeElement);
  screen.replaceChildren(...content);
  if (focused) $('.scroll', screen).focus({ preventScroll: true });
}

/** The screen before the listing is known, or when there is none. */
const drawNoAd = (...content) => fillAd(scroller('Оголошення', backLink(), h('div', { class: 'page' }, ...content)));

let adRun = 0;
enter.ad = async ({ id }) => {
  const run = ++adRun;
  const brief = known.get(id);
  if (brief) drawAd(brief, false);
  else drawNoAd(ghosts(1));
  try {
    const full = await api(`/ads/${encodeURIComponent(id)}`);
    if (run !== adRun) return;
    const ad = remember(full);
    ad.viewed = true;
    for (const list of Object.values(lists)) list.redraw(ad);
    drawAd(ad, true);
  } catch (error) {
    if (run !== adRun || route.view !== 'ad') return;
    const failure = errorState(error, () => enter.ad({ id }));
    if (error.status === 404) {
      drawNoAd(h('div', { class: 'state' }, h('h2', {}, 'Цього оголошення вже немає'),
        h('p', { class: 'muted' }, 'Його зняли, або посилання застаріло.'), button('До пошуку', leaveAd)));
    } else if (brief) {
      drawAd(brief, false, failure);
      toast('Подробиці не завантажились');       // what failed is below the photo and may be out of sight
    } else drawNoAd(failure);
  }
};

const backLink = () => !nativeBack && h('button', { type: 'button', class: 'back', onclick: goBack }, icon('i-left'), 'Назад');

function gallery(ad) {
  const urls = (ad.photos ?? [ad.photo]).map((raw) => photoUrl(raw, 1000)).filter(Boolean);
  const none = (text) => h('div', { class: 'page', style: 'padding-bottom:0' }, h('div', { class: 'nophoto' }, icon('i-nophoto'), text));
  if (!urls.length) return none('Без фото');
  const strip = h('div', { class: 'strip', tabindex: '-1' });
  const count = h('span', { class: 'count' });
  const at = () => Math.round(strip.scrollLeft / (strip.clientWidth || 1));
  const turn = (step) => { const i = at() + step; requestAnimationFrame(() => strip.scrollTo({ left: i * strip.clientWidth })); };
  const drawCount = () => {
    // Before the full listing arrives only the first photo is known, but the number of them is too
    const total = ad.photos ? strip.children.length : ad.photos_count;
    count.textContent = `${at() + 1} / ${total}`;
    box.classList.toggle('single', total < 2);
  };
  const arrow = (cls, name, label, step) => h('button', { type: 'button', class: `turn ${cls}`, 'aria-label': label, onclick: () => turn(step) }, icon(name));
  const box = h('div', { class: 'gallery' }, strip, count,
    arrow('prev', 'i-left', 'Попереднє фото', -1), arrow('next', 'i-right', 'Наступне фото', 1),
    h('button', { type: 'button', class: 'tap shut', 'aria-label': 'Закрити', onclick: () => { box.classList.remove('full'); turn(0); } }, icon('i-close')));
  strip.append(...urls.map((src, i) => {
    const slide = h('button', {
      type: 'button', 'aria-label': `Фото ${i + 1}, на весь екран`, onclick: () => { box.classList.toggle('full'); turn(0); },
    }, h('img', { src, alt: '', decoding: 'async', loading: i > 1 ? 'lazy' : null, onerror: () => {
      slide.remove();
      if (strip.children.length) drawCount();
      else box.replaceWith(none('Фото не завантажились'));
    } }));
    return slide;
  }));
  strip.addEventListener('scroll', drawCount, { passive: true });
  drawCount();
  return box;
}

function marketPart(ad) {
  if (!ad.market) return null;
  const { percent, local, usual } = ad.market;
  const verdict = Math.abs(percent) < 3 ? 'Ціна як у схожих' : `На ${Math.abs(percent)}% ${percent < 0 ? 'дешевше' : 'дорожче'} за схожі`;
  const at = 50 + Math.max(-50, Math.min(50, percent));
  const similar = `${roomName(ad.rooms)}-кімнатні такої площі, ${local ? area(ad) : 'увесь Львів'}`;
  return h('section', {}, h('h2', {}, verdict), h('p', { class: 'muted small' }, similar),
    h('div', { class: 'scale', 'aria-hidden': 'true' }, h('i'), h('b', { class: percent >= 15 || isOdd(ad) ? 'over' : null, style: `left:calc(8px + (100% - 16px) * ${at / 100})` })),
    h('div', { class: 'legend' }, h('span', {}, 'дешевше'), h('span', {}, `зазвичай ${about(usual)}`), h('span', {}, 'дорожче')));
}

function factsPart(ad) {
  const rows = [
    ['Здає', ad.owner ? 'Власник' : 'Агенція'],
    ['Акаунт продавця', ad.seller_age],
    ['Телефон', ad.phone && h('a', { href: `tel:${ad.phone.replace(/[^+\d]/g, '')}` }, ad.phone)],
    ['Комуналка', ad.utilities && { входить: 'Входить у ціну', окремо: 'Окремо' }[ad.utilities]],
    ['Комісія', ad.commission && { немає: 'Немає', половина: money(ad.price / 2), повна: money(ad.price) }[ad.commission]],
    ['Депозит', ad.deposit && `За ${months(ad.deposit)}`],
    ['Мінімальний термін', ad.min_term && months(ad.min_term)],
    ['Тварини', ad.pets && { так: 'Можна', ні: 'Не можна' }[ad.pets]],
    ['Діти', ad.kids && { так: 'Можна', ні: 'Не можна' }[ad.kids]],
    ['Резервне живлення', ad.backup_power && capital(ad.backup_power)],
    ['Ремонт', ad.renovation],
    ['Оголошення', ad.posted && capital(ad.posted)],
    ['Джерела', ad.sources.join(', ')],
  ].filter(([, value]) => value);
  return h('section', {}, h('h2', {}, 'Подробиці'), h('dl', { class: 'facts' }, rows.map(([term, value]) => [h('dt', {}, term), h('dd', {}, value)])));
}

/** The same flat is often given to several agencies, and they ask different money for it. */
function copiesPart(ad) {
  const rows = ad.copies.filter((copy) => https(copy.url));
  if (!rows.length) return null;
  return h('section', {}, h('h2', {}, `Ця ж ${ad.rooms === ROOM ? 'кімната' : 'квартира'} в інших оголошеннях`), h('ul', { class: 'copies' }, rows.map((copy) => h('li', {},
    h('button', { type: 'button', onclick: () => openLink(copy.url) },
      h('b', {}, money(copy.price)),
      h('span', { class: 'muted' }, [copy.site, copy.owner ? 'власник' : 'агенція', copy.warn && 'обережно'].filter(Boolean).join(' · ')),
      icon('i-right', 'icon s'))))));
}

const NOTES = {
  street: 'Приблизно: відома вулиця, а номер будинку не вказано.',
  district: 'Адреси в оголошенні немає, показано центр району.',
};

function wherePart(ad, settled) {
  const kind = precision(ad);
  const canRoute = settled && kind !== 'none' && kind !== 'district' && https(ad.route);
  const mini = kind !== 'none' && h('div', { class: 'mini' });
  if (mini && settled) {
    // The library is heavy, it is loaded only when somebody scrolls down to the map
    const watch = new IntersectionObserver(([seen]) => {
      if (!seen.isIntersecting) return;
      watch.disconnect();
      pointMap(mini, ad);
    }, { rootMargin: '200px' });
    watch.observe(mini);
  }
  return h('section', {},
    h('div', { class: 'where' },
      h('div', {}, h('h2', {}, ad.address ?? address(ad)), ad.address && ad.district && h('p', { class: 'muted' }, area(ad)),
        walkLine(ad, true) && h('p', { class: 'muted' }, walkLine(ad, true))),
      canRoute && h('button', { type: 'button', class: 'square route', 'aria-label': 'Маршрут у Google Maps', title: 'Маршрут у Google Maps', onclick: () => openLink(ad.route) }, icon('gmaps', ''))),
    mini, NOTES[kind] && h('p', { class: 'hint' }, NOTES[kind]));
}

function aboutPart(ad) {
  if (!ad.description) return null;
  const text = h('p', { class: 'about' }, ad.description);
  const long = ad.description.length > 420 || ad.description.split('\n').length > 9;
  if (long) text.classList.add('cut');
  const open = long && button('Показати весь опис', () => { text.classList.remove('cut'); open.remove(); }, 'link');
  return h('section', {}, h('h2', {}, 'Опис'), text, open);
}

function share(ad) {
  const url = https(ad.url)?.href;
  if (!url) return;
  const text = `${money(ad.price)}, ${facts(ad).replaceAll(' · ', ', ')}. ${address(ad)}`;
  const link = `https://t.me/share/url?url=${encodeURIComponent(url)}&text=${encodeURIComponent(text)}`;
  if (tg?.openTelegramLink) tg.openTelegramLink(link);
  else openLink(link);
}

function report(ad) {
  const act = (label, name, kind, done) => h('button', {
    type: 'button', class: 'btn stack', onclick: () => { sheet.close(); leaveAd(); dismiss(ad, kind, done); },
  }, icon(name, 'icon s'), label);
  openSheet('Що не так?',
    act('Уже здано', 'i-check', 'rented', 'Дякую, більше не покажу'),
    act('Схоже на шахраїв', 'i-flag', 'scam', 'Дякую, це допоможе іншим'),
    act('Мені не підходить', 'i-hide', 'hide', 'Сховано'));
}

/** `full` when the details have come, `failure` is what to show when they have not. */
function drawAd(ad, full, failure = null) {
  dropPointMap();
  const goneNote = full && ad.gone && h('div', { class: 'notice' }, icon('i-alert'), h('p', {}, 'Оголошення зняли. Найімовірніше, житло вже здали.'));
  const riskNote = ad.risk && !goneNote && h('div', { class: 'notice' }, icon('i-alert'), h('div', {}, h('p', {}, `${ad.risk_title}: ${ad.risk.replace(/\.$/, '')}.`), h('p', { class: 'muted small' }, 'Не переказуй гроші до огляду.')));
  const box = $('#ad .scroll');
  const same = box && $('#ad').dataset.id === ad.id;
  const top = same ? box.scrollTop : 0;
  const zoomed = same && $('#ad .gallery.full');
  $('#ad').dataset.id = ad.id;
  fillAd(
    scroller('Оголошення', backLink(), gallery(ad), h('div', { class: 'page ad' },
      goneNote, riskNote,
      h('section', {}, h('h1', { class: 'price' }, money(ad.price)), costLine(ad) && h('p', { class: 'muted' }, costLine(ad)),
        h('p', { class: 'below' }, facts(ad)), reasonList(ad)),
      marketPart(ad),
      wherePart(ad, full || failure),
      full && copiesPart(ad),
      full && factsPart(ad),
      full && aboutPart(ad),
      full && h('section', {}, h('button', { type: 'button', class: 'btn', onclick: () => report(ad) }, icon('i-flag', 'icon s'), 'Щось не так')),
      !full && (failure ?? ghosts(1)))),
    h('div', { class: 'bar' }, h('div', {},
      likeButton(ad, 'square'),
      h('button', { type: 'button', class: 'square', 'aria-label': 'Поділитися', onclick: () => share(ad) }, icon('i-share')),
      ad.phone && h('a', { class: 'square', href: `tel:${ad.phone.replace(/[^+\d]/g, '')}`, 'aria-label': `Подзвонити ${ad.phone}` }, icon('i-phone')),
      https(ad.url) && button(`Відкрити на ${siteName(ad)}`, () => openLink(ad.url), 'btn main wide'))));
  if (top) $('#ad .scroll').scrollTop = top;
  if (zoomed) $('#ad .gallery')?.classList.add('full');
}

// ---------------------------------------------------------------- maps: MapLibre with OpenFreeMap tiles

const LIB = 'https://cdn.jsdelivr.net/npm/maplibre-gl@6.23.1/dist/';
const HASH = {
  'maplibre-gl.mjs': 'sha384-5JKYOf952FMbke/L/yT2gDmThpALZY9TcxlRgcdksJ1g0GtVdCIq46Jn7EqDZqmY',
  'maplibre-gl.css': 'sha384-0VSxjfmKF/t6E4OLAwRKd90fl8AF2H9tSH2JdL/wZEGOZ02aH7SJvhJj29HLYGS8',
  'maplibre-gl-worker.mjs': 'sha384-MJFPzhRoR8RQY3I/RZGnXEirJ79TFbwW2imAqN2rAevm/S8dHKh4Qn8kVMsSpFIE',
};

let library = null;
function loadMaps() {
  const load = (tag, name, props) => new Promise((resolve, reject) => {
    const from = tag === 'link' ? 'href' : 'src';
    document.head.append(h(tag, { ...props, [from]: LIB + name, integrity: HASH[name], crossorigin: 'anonymous', onload: resolve, onerror: () => reject(new Error(name)) }));
  });
  library ??= (async () => {
    const worker = fetch(LIB + 'maplibre-gl-worker.mjs', { integrity: HASH['maplibre-gl-worker.mjs'] }).then((r) => r.text());
    await Promise.all([worker, load('link', 'maplibre-gl.css', { rel: 'stylesheet' }), load('script', 'maplibre-gl.mjs', { type: 'module' })]);
    // The tag above has checked the hash and filled the module cache, so this import does not
    // go to the network again. The worker is given from memory for the same reason.
    const lib = await import(LIB + 'maplibre-gl.mjs');
    lib.setWorkerUrl(URL.createObjectURL(new Blob([await worker], { type: 'text/javascript' })));
    return lib;
  })().catch((error) => { library = null; throw error; });
  return library;
}

/** The stock dark style is nearly black with unreadable street names. */
function repaint({ id, type, paint = {} }) {
  if (type === 'symbol') Object.assign(paint, { 'text-color': '#b9c3cd', 'text-halo-color': '#1a232c', 'text-halo-width': 1.2 });
  else if (type === 'background') paint['background-color'] = '#1f2933';
  else if (/^(highway|road)/.test(id)) paint[`${type}-color`] = /casing/.test(id) ? '#1a232c' : '#3d4a57';
  else if (/^(railway|aeroway)/.test(id)) paint[`${type}-color`] = '#313d49';
  else if (/^water/.test(id)) paint[`${type}-color`] = '#16303f';
  else if (/wood|park/.test(id)) {
    paint[`${type}-color`] = '#20332f';
    delete paint['fill-pattern'];
  }
  else if (id === 'building') paint[`${type}-color`] = '#28343f';
  else if (/^land/.test(id)) paint[`${type}-color`] = '#222d37';
}

const styles = {};
async function mapStyle() {
  const name = isDark() ? 'dark' : 'positron';
  if (!styles[name]) {
    const response = await fetch(`https://tiles.openfreemap.org/styles/${name}`);
    if (!response.ok) throw new Error(`style ${response.status}`);
    const style = await response.json();
    // Road number shields log a warning for every road without a number, and nobody needs them here
    style.layers = style.layers.filter((layer) => !layer.id.includes('shield'));
    for (const layer of style.layers) {
      if (name === 'dark') repaint(layer);
      // The stock labels are doubled in Latin, here the local name is enough
      if (JSON.stringify(layer.layout?.['text-field'] ?? '').includes('name')) {
        layer.layout['text-field'] = ['coalesce', ['get', 'name:uk'], ['get', 'name']];
      }
    }
    styles[name] = style;
  }
  return structuredClone(styles[name]);
}

const WORDS = {
  'AttributionControl.ToggleAttribution': 'Джерела мапи',
  'CooperativeGesturesHandler.WindowsHelpText': 'Ctrl і коліщатко змінюють масштаб',
  'CooperativeGesturesHandler.MacHelpText': '⌘ і коліщатко змінюють масштаб',
  'CooperativeGesturesHandler.MobileHelpText': 'Рухай мапу двома пальцями',
  'Map.Title': 'Мапа',
};

async function createMap(container, options) {
  const [lib, style] = await Promise.all([loadMaps(), mapStyle()]);
  const map = new lib.Map({
    container, style, locale: WORDS, attributionControl: { compact: true }, dragRotate: false, pitchWithRotate: false,
    touchPitch: false, maxZoom: 18, minZoom: 8, fadeDuration: 0, ...options,
  });
  map.touchZoomRotate.disableRotation();
  return { lib, map };
}

const token = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function circle({ lat, lon }, metres) {
  const points = Array.from({ length: 65 }, (_, i) => {
    const angle = (i / 64) * 2 * Math.PI;
    return [lon + (metres * Math.cos(angle)) / (111320 * Math.cos((lat * Math.PI) / 180)), lat + (metres * Math.sin(angle)) / 110540];
  });
  return { type: 'Feature', properties: {}, geometry: { type: 'Polygon', coordinates: [points] } };
}

let point = null;              // the only small map alive: every one holds a WebGL context
let pointRun = 0;
function dropPointMap() { pointRun += 1; point?.remove(); point = null; }

/** A small map with one place: a dot, or a circle when the place is known roughly. */
async function pointMap(box, spot) {
  dropPointMap();
  const run = pointRun;
  box.replaceChildren();
  const holder = h('div', { style: 'position:absolute;inset:0' });
  box.append(holder);
  const metres = { street: 300, district: 1500 }[spot.precision];
  try {
    const { lib, map } = await createMap(holder, {
      center: [spot.lon, spot.lat], zoom: { house: 15, street: 14, district: 12 }[spot.precision], cooperativeGestures: true,
    });
    if (run !== pointRun) { map.remove(); return; }
    point = map;
    if (!metres) new lib.Marker({ element: h('div', { class: 'pin' }) }).setLngLat([spot.lon, spot.lat]).addTo(map);
    else map.on('style.load', () => {
      const color = token('--accent-text');
      map.addSource('area', { type: 'geojson', data: circle(spot, metres) });
      map.addLayer({ id: 'area', type: 'fill', source: 'area', paint: { 'fill-color': color, 'fill-opacity': 0.2 } });
      map.addLayer({ id: 'edge', type: 'line', source: 'area', paint: { 'line-color': color, 'line-width': 2 } });
    });
  } catch (error) {
    console.warn('map', error);
    if (run === pointRun) box.replaceChildren(h('p', { class: 'hint', style: 'padding:16px' }, 'Мапа не завантажилась.'));
  }
}

const mapScreen = {
  stale: true,
  map: null,
  ads: [],

  build() {
    this.canvas = h('div', { id: 'canvas' });
    this.note = h('p', { class: 'note', hidden: true });
    this.picked = h('div', { id: 'picked', hidden: true });
    this.cover = h('div', { class: 'state' });
    $('#map').append(this.canvas, this.note, this.picked, this.cover);
  },

  async open() {
    this.map?.resize();
    if (!this.stale) return;
    this.stale = false;
    this.loading = true;
    const run = this.run = Symbol('run');
    this.cover.replaceChildren(h('p', { class: 'muted' }, 'Завантажую мапу…'));
    try {
      const late = new Promise((_, reject) => { setTimeout(reject, PATIENCE, new Error('timeout')); });
      const [page] = await Promise.race([Promise.all([api('/ads?all=1'), this.create()]), late]);
      if (run !== this.run) return;
      this.ads = page.items.map(remember);
      this.draw();
      this.cover.hidden = true;
    } catch (error) {
      if (run !== this.run) return;
      console.warn('map', error);
      this.stale = true;
      this.cover.hidden = false;
      this.cover.replaceChildren(error instanceof ApiError ? errorState(error, () => this.open())
        : h('div', { class: 'state', style: 'position:static' }, h('h2', {}, 'Мапа не завантажилась'),
          h('p', { class: 'muted' }, 'Перевір інтернет. Якщо не допоможе, усі оголошення є в Пошуку.'), button('Спробувати ще раз', () => this.open())));
    }
    this.loading = false;
  },

  remove(id) {
    // The answer on its way may still have the listing
    if (this.loading) this.stale = true;
    else if (this.ads.length) {
      this.ads = this.ads.filter((ad) => ad.id !== id);
      this.draw();
    }
  },

  /** One map, however many times the screen is opened while it loads. */
  create() {
    this.making ??= this.make().catch((error) => { this.making = null; throw error; });
    return this.making;
  },

  async make() {
    const { lib, map } = await createMap(this.canvas, { center: [24.0297, 49.8397], zoom: 11.5 });
    this.map = map;
    this.lib = lib;
    map.on('style.load', () => this.layers());
    map.on('click', (event) => this.tap(event));
    await new Promise((resolve) => map.once('style.load', resolve));
  },

  data() {
    return {
      type: 'FeatureCollection',
      features: this.ads.filter((ad) => ['house', 'street'].includes(precision(ad))).map((ad) => ({
        type: 'Feature', geometry: { type: 'Point', coordinates: [ad.lon, ad.lat] },
        properties: { id: ad.id, price: digits(ad.price).replace('\u00a0', ' '), exact: ad.precision === 'house' },
      })),
    };
  },

  /** Runs again after every change of the style, which drops all sources and images. */
  layers() {
    const { map } = this;
    const [accent, bg, text] = ['--accent', '--bg', '--text'].map(token);
    const plate = (fill, edge) => {
      const canvas = h('canvas', { width: 48, height: 48 });
      const pen = canvas.getContext('2d');
      pen.beginPath();
      pen.roundRect(2, 2, 44, 44, 10);
      pen.fillStyle = fill;
      pen.fill();
      pen.lineWidth = 3;
      pen.strokeStyle = edge;
      pen.stroke();
      return pen.getImageData(0, 0, 48, 48);
    };
    const shape = { pixelRatio: 2, stretchX: [[14, 34]], stretchY: [[14, 34]], content: [12, 8, 36, 40] };
    map.addImage('exact', plate(accent, accent), shape);
    map.addImage('rough', plate(bg, accent), shape);
    map.addImage('chosen', plate(text, text), shape);
    map.addSource('ads', { type: 'geojson', data: this.data(), cluster: true, clusterRadius: 46, clusterMaxZoom: 17 });
    map.addLayer({
      id: 'groups', type: 'circle', source: 'ads', filter: ['has', 'point_count'],
      paint: { 'circle-color': accent, 'circle-stroke-color': bg, 'circle-stroke-width': 2, 'circle-radius': ['step', ['get', 'point_count'], 16, 10, 20, 50, 25] },
    });
    map.addLayer({
      id: 'numbers', type: 'symbol', source: 'ads', filter: ['has', 'point_count'], paint: { 'text-color': '#ffffff' },
      layout: { 'text-field': ['to-string', ['get', 'point_count']], 'text-font': ['Noto Sans Bold'], 'text-size': 14, 'text-allow-overlap': true },
    });
    const prices = (id, filter, image, color) => map.addLayer({
      id, type: 'symbol', source: 'ads', filter, paint: { 'text-color': color },
      layout: {
        'text-field': ['get', 'price'], 'text-font': ['Noto Sans Bold'], 'text-size': 13, 'icon-image': image, 'icon-text-fit': 'both',
        'icon-text-fit-padding': [2, 3, 2, 3], 'icon-allow-overlap': true, 'text-allow-overlap': true,
      },
    });
    const single = ['!', ['has', 'point_count']];
    prices('prices', single, ['case', ['get', 'exact'], 'exact', 'rough'], ['case', ['get', 'exact'], '#ffffff', text]);
    prices('chosen', ['==', ['get', 'id'], this.chosen ?? ''], 'chosen', bg);
  },

  draw() {
    this.pick([]);
    const data = this.data();
    this.map.getSource('ads')?.setData(data);
    const lost = this.ads.length - data.features.length;
    const parts = [
      !this.ads.length && 'Під твої фільтри зараз нічого немає. Що послабити, підкаже Пошук.',
      lost > 0 && `${data.features.length ? 'Ще ' : ''}${flats(lost, me.prefs.rooms)} без точного місця, дивись у Пошуку.`,
      data.features.some((f) => !f.properties.exact) && 'Контур: відома лише вулиця.',
    ].filter(Boolean);
    this.note.textContent = parts.join(' ');
    this.note.hidden = !parts.length;

    this.home?.remove();
    if (place()) {
      const mark = h('div', { class: 'mark', role: 'img', 'aria-label': place(), title: place() }, icon('i-flag'));
      // The mark stands on a stem of 10 px, so that it does not cover the number of flats at the place
      this.home = new this.lib.Marker({ element: mark, anchor: 'bottom', offset: [0, -10] }).setLngLat([me.prefs.place_lon, me.prefs.place_lat]).addTo(this.map);
    }
    if (this.seen !== me.prefs) {
      const spots = data.features.map((f) => f.geometry.coordinates);
      if (spots.length) {
        // One flat far outside the city must not shrink all the others into a single dot
        const trim = (axis) => { const all = spots.map((spot) => spot[axis]).sort((a, b) => a - b); const cut = Math.floor(all.length * 0.04); return [all[cut], all.at(-1 - cut)]; };
        const [west, east] = trim(0), [south, north] = trim(1);
        const bounds = new this.lib.LngLatBounds([west, south], [east, north]);
        if (place()) bounds.extend([me.prefs.place_lon, me.prefs.place_lat]);
        this.map.fitBounds(bounds, { padding: { top: 90, bottom: 40, left: 40, right: 40 }, maxZoom: 15, animate: false });
      }
      this.seen = me.prefs;
    }
  },

  async tap({ point: at }) {
    const near = 12;             // a finger is wider than a price tag
    const hits = this.map.queryRenderedFeatures([[at.x - near, at.y - near], [at.x + near, at.y + near]], { layers: ['prices', 'chosen', 'groups'] });
    if (!hits.length) { this.pick([]); return; }
    const far = (hit) => { const p = this.map.project(hit.geometry.coordinates); return (p.x - at.x) ** 2 + (p.y - at.y) ** 2; };
    const [hit] = hits.sort((a, b) => far(a) - far(b));
    haptic();
    if (!hit.properties.cluster) { this.pick([hit.properties.id]); return; }
    const source = this.map.getSource('ads');
    const { cluster_id: group, point_count: size } = hit.properties;
    const zoom = await source.getClusterExpansionZoom(group);
    // Flats of one house never come apart, so they are shown as a list
    if (zoom > 17 || this.map.getZoom() >= 16.5) {
      const leaves = await source.getClusterLeaves(group, size, 0);
      this.pick(leaves.map((leaf) => leaf.properties.id));
    } else this.map.easeTo({ center: hit.geometry.coordinates, zoom });
  },

  pick(ids) {
    this.chosen = ids.length === 1 ? ids[0] : null;
    if (this.map.getLayer('chosen')) this.map.setFilter('chosen', ['==', ['get', 'id'], this.chosen ?? '']);
    this.picked.replaceChildren(...ids.map((id) => this.brief(known.get(id))));
    this.picked.scrollTop = 0;
    this.picked.hidden = !ids.length;
    document.body.toggleAttribute('data-picked', ids.length > 0);
  },

  brief(ad) {
    const src = photoUrl(ad.photo, 240);
    const box = h('article', { class: src ? 'brief' : 'brief bare' },
      src && h('img', { src, alt: '', onerror: (event) => { event.target.remove(); box.classList.add('bare'); } }),
      h('div', { class: 'small' }, likeButton(ad), priceButton(ad), dealLine(ad),
        h('p', {}, facts(ad)), h('p', {}, ad.address ?? address(ad)), walkLine(ad) && h('p', { class: 'muted' }, walkLine(ad))));
    return box;
  },

  async restyle() {
    if (this.map) this.map.setStyle(await mapStyle(), { diff: false });
  },
};
enter.map = () => mapScreen.open();

// ---------------------------------------------------------------- start

function onTheme() {
  applyTheme();
  mapScreen.restyle().catch(() => {});
  // Only the small map has colours of its own, and it comes with the details
  if (route.view === 'ad' && known.get(route.id)?.photos) drawAd(known.get(route.id), true);
}

async function start() {
  try { me = await api('/me'); } catch (error) {
    $('#start').replaceChildren(h('div', { class: 'page' }, errorState(error, () => location.reload())));
    tg?.ready?.();
    return;
  }
  draft = structuredClone(me.prefs);
  buildFeed();
  buildSaved();
  buildFilters();
  mapScreen.build();
  syncForm();
  drawBadge();
  $('#tabs').hidden = false;
  for (const tab of document.querySelectorAll('nav button')) tab.addEventListener('click', () => { haptic(); openTab(tab.dataset.tab); });

  const first = history.state?.view ? history.state : fromAddress();
  if (first.view === 'ad' && !history.state?.view) {
    // "Back" from a listing opened by a link leads to the list, not out of the app
    history.replaceState({ view: 'feed' }, '');
    history.pushState(first, '');
  } else history.replaceState(first, '');
  show(first);
  tg?.ready?.();
}

window.addEventListener('popstate', (event) => {
  if (!me) return;
  left = -Infinity;
  if (sheet.open) sheet.close();
  // No state means that the address was changed by hand
  show(event.state?.view ? event.state : fromAddress());
});
document.addEventListener('keydown', ({ key }) => { if (key === 'Escape' && !sheet.open && $('.gallery.full')) goBack(); });
nativeBack?.onClick(goBack);
tg?.onEvent?.('themeChanged', onTheme);
tg?.onEvent?.('fullscreenChanged', applyTheme);
darkSystem.addEventListener('change', onTheme);

// The tabs come back a moment after the typing: at once they would move the button from under
// the finger that has just left the field for it, and take the second tap of a double one
let typing;
document.addEventListener('focusin', ({ target }) => {
  if (!target.matches('.field')) return;
  clearTimeout(typing);
  document.body.classList.add('typing');
});
document.addEventListener('focusout', () => {
  clearTimeout(typing);
  typing = setTimeout(() => document.body.classList.remove('typing'), 400);
});

applyTheme();
tg?.expand?.();
// A swipe down inside a list must not close the app
if (since('7.7')) tg.disableVerticalSwipes();
start();
