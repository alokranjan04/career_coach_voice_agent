// Counts this page view for the site's own analytics (agent/analytics.py): the page,
// how this visit arrived, and whether it's the first visit today. No cookies and no
// visitor ID: only today's date is kept in this browser, so a person counts once a day.
// Browsers that send Global Privacy Control or Do Not Track aren't counted.
(() => {
  try {
    if (navigator.globalPrivacyControl || navigator.doNotTrack === "1") return;
    const KEY = "tyj_last_visit_day";
    const today = new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });  // YYYY-MM-DD, IST
    let last = null;
    try { last = localStorage.getItem(KEY); localStorage.setItem(KEY, today); } catch (_) { /* private mode */ }
    const params = new URLSearchParams(location.search);
    const external = document.referrer && new URL(document.referrer).host !== location.host;
    const body = {
      path: location.pathname,
      referrer: external ? document.referrer.slice(0, 200) : "",
      first_today: last !== today,
      returning: Boolean(last) && last !== today,
    };
    for (const k of ["utm_source", "utm_medium", "utm_campaign", "ref"]) {
      if (params.get(k)) body[k] = params.get(k).slice(0, 80);
    }
    fetch("/api/visit", {
      method: "POST", keepalive: true, credentials: "same-origin",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }).catch(() => {});
  } catch (_) { /* analytics must never break the page */ }
})();
