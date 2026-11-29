// First-touch attribution: where this visitor first came from (UTM tags, a friend's
// referral link, or the referring site). Kept in localStorage for 30 days so a
// signup days later is still credited to the channel that brought them, and sent
// with the verification and the call request. The server cleans every value.
const KEY = "tyj_first_touch";
const MAX_AGE_MS = 30 * 24 * 3600 * 1000;

function read() {
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) || "null");
    return saved && Date.now() - saved.at < MAX_AGE_MS ? saved : null;
  } catch (_) {
    return null;
  }
}

function capture() {
  const params = new URLSearchParams(location.search);
  const tags = {};
  for (const k of ["utm_source", "utm_medium", "utm_campaign", "ref"]) {
    const v = params.get(k);
    if (v) tags[k] = v.slice(0, 80);
  }
  const external = document.referrer && new URL(document.referrer).host !== location.host;
  const saved = read();
  // A referral link always wins (it carries a free call); otherwise keep the first touch.
  if (saved && !tags.ref) return saved;
  const touch = {
    ...tags,
    referrer: external ? document.referrer.slice(0, 200) : (saved?.referrer || ""),
    landing: location.pathname.slice(0, 120),
    at: Date.now(),
  };
  try { localStorage.setItem(KEY, JSON.stringify(touch)); } catch (_) { /* private mode: send once */ }
  return touch;
}

let current = null;
try { current = capture(); } catch (_) { current = null; }

export function getAttribution() {
  const { at, ...rest } = current || read() || {};
  return rest;
}

export function invitedByFriend() {
  return Boolean(getAttribution().ref);
}
