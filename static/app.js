// Web client. The hero card asks for a resume and (optionally) a job description,
// then two buttons choose coaching or interview practice; a short second screen
// asks where to call. Then verify the number once (voice code), pay if the free
// calls are used up, send everything to /api/call, and follow the call live.
import { friendlyOtpError, getConfig, getSession, sendCode, toE164 } from "/static/otp.js";
import { getAttribution, invitedByFriend } from "/static/attribution.js";

const $ = (id) => document.getElementById(id);
const POLL_MS = 3000;
const POLL_LIMIT_MS = 20 * 60 * 1000;

const MESSAGES = {
  calling: ["ringing", "Calling you now… please pick up when your phone rings."],
  answered: ["speaking", "Connecting you to Ava…"],
  in_call: ["speaking", "You're on the call with Ava."],
  completed: ["done", "Great call! Your summary, plan and resources are on their way to your inbox."],
  ended: ["", "The call has ended. If it ended early, you can request another call in a few minutes."],
  no_answer: ["", "We couldn't reach you. Check your phone is on and try again in a few minutes."],
  failed: ["", "We couldn't place the call. Please try again."],
};
const TIMELINE = { calling: 0, answered: 1, in_call: 1, completed: 3, ended: 2, no_answer: 0, failed: 0 };

let cfg = null;
let session = { phone: "" };
let currentSid = "";          // the call being followed on the page
let currentMode = "coaching"; // "coaching" or "interview"

function setStatus(el, text, isError = false) {
  el.textContent = text;
  el.classList.toggle("error", isError);
}

function busy(button, on) {
  button.disabled = on;
  button.classList.toggle("loading", on);
}

function showPanel(name) {
  $("setup-form").hidden = name !== "form";
  $("otp").hidden = name !== "otp";
  $("pay").hidden = name !== "pay";
  $("booked").hidden = name !== "booked";
  $("verified-panel").hidden = name !== "verified";
}

// ---------- booking a call for later ----------
// Times are shown and suggested in IST (UTC+5:30, no daylight saving); the server
// checks the same window: 10 minutes to 7 days ahead, starting 8 am to 10 pm.
const IST_MS = 5.5 * 3600 * 1000;
const istLabel = (at) => new Date(at * 1000).toLocaleString("en-IN", {
  timeZone: "Asia/Kolkata", weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit",
});
const okTime = (at) => {
  const now = Date.now() / 1000;
  const hour = new Date(at * 1000 + IST_MS).getUTCHours();
  return at >= now + 600 && at <= now + 7 * 86400 && hour >= 8 && hour < 22;
};

function suggestedSlots() {
  const now = Date.now();
  const ist = new Date(now + IST_MS);  // read with getUTC* to get IST fields
  const at = (dayOffset, h, m = 0) =>
    (Date.UTC(ist.getUTCFullYear(), ist.getUTCMonth(), ist.getUTCDate() + dayOffset, h, m) - IST_MS) / 1000;
  const inAnHour = Math.ceil((now / 1000 + 3600) / 1800) * 1800;  // next half hour, an hour from now
  const options = [
    [inAnHour, "In about an hour"], [at(0, 19), "Today, 7 pm"], [at(0, 21), "Today, 9 pm"],
    [at(1, 9), "Tomorrow, 9 am"], [at(1, 19), "Tomorrow, 7 pm"],
  ];
  return options.filter(([t]) => okTime(t)).slice(0, 4);
}

function startLabel() {
  const at = Number($("schedule_at").value);
  if (at) return `🕗 Book my call for ${istLabel(at)}`;
  return currentMode === "interview" ? "🎤 Start my interview practice" : "📞 Call me now";
}

function setSchedule(at) {
  $("schedule_at").value = at ? String(Math.round(at)) : "";
  document.querySelectorAll("#slot-chips .slot").forEach((b) => {
    const on = Number(b.dataset.at) === Math.round(at || 0);
    b.classList.toggle("active", on);
    b.setAttribute("aria-checked", String(on));
  });
  $("start-btn").querySelector(".btn-label").textContent = startLabel();
}

function openSchedule(open) {
  $("schedule-panel").hidden = !open;
  $("schedule-toggle").hidden = open || !cfg?.scheduling_available;
  $("schedule-toggle").setAttribute("aria-expanded", String(open));
  if (!open) {
    $("schedule-custom").value = "";
    return setSchedule(0);
  }
  const slots = suggestedSlots();
  $("slot-chips").replaceChildren(...slots.map(([t, text]) => Object.assign(document.createElement("button"), {
    type: "button", className: "slot", textContent: text, role: "radio",
    onclick: () => { $("schedule-custom").value = ""; setSchedule(t); },
  })));
  $("slot-chips").querySelectorAll(".slot").forEach((b, i) => { b.dataset.at = String(Math.round(slots[i][0])); });
  const local = (ms) => new Date(ms - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  $("schedule-custom").min = local(Date.now() + 15 * 60000);
  $("schedule-custom").max = local(Date.now() + 7 * 86400000);
  if (slots.length) setSchedule(slots[0][0]);
}

$("schedule-toggle").addEventListener("click", () => openSchedule(true));
$("schedule-clear").addEventListener("click", () => openSchedule(false));
$("schedule-custom").addEventListener("change", () => {
  const at = new Date($("schedule-custom").value).getTime() / 1000;
  if (!at) return;
  if (!okTime(at)) {
    setSchedule(0);
    return setStatus($("setup-status"), "Please pick a time between 8 am and 10 pm, at least 10 minutes from now and within 7 days.", true);
  }
  setStatus($("setup-status"), "");
  setSchedule(at);
});

function showBooked(booking) {
  const what = booking.mode === "interview" ? "interview practice" : "coaching call";
  $("booked-text").textContent = `Ava will call you on ${booking.label} (IST) for your ${what}. `
    + "We've emailed you a confirmation. Keep your phone close!";
  setStatus($("booked-status"), "");
  showPanel("booked");
}

$("booked-done").addEventListener("click", async () => {
  session = await getSession();
  renderSession();
  openSchedule(false);
  showPanel("form");
  showScreen("input");
});

async function cancelBooking() {
  const res = await fetch("/api/schedule/cancel", { method: "POST", credentials: "same-origin" });
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || "Couldn't cancel. Please try again.");
  session = await getSession();
  renderSession();
}

$("booked-cancel").addEventListener("click", async () => {
  try {
    await cancelBooking();
    openSchedule(false);
    showPanel("form");
    showScreen("input");
    setStatus($("setup-status"), "Your booked call is cancelled.");
  } catch (err) {
    setStatus($("booked-status"), err.message, true);
  }
});

function renderScheduledNote() {
  const note = $("scheduled-note");
  const s = session.scheduled;
  note.hidden = !s;
  if (!s) return;
  const cancel = Object.assign(document.createElement("button"), {
    type: "button", className: "btn btn-link inline-link", textContent: "Cancel",
  });
  cancel.addEventListener("click", async () => {
    try { await cancelBooking(); setStatus($("setup-status"), "Your booked call is cancelled."); }
    catch (err) { setStatus($("setup-status"), err.message, true); }
  });
  note.replaceChildren(`📅 Ava will call you on ${s.label} (IST). `, cancel);
}

// Returning users with a saved profile can leave phone, name and email blank:
// the server falls back to the verified number and what's on file.
function renderOnFile() {
  const known = Boolean(session.phone && session.has_profile);
  if (known) $("allow_review").checked = Boolean(session.allow_review);  // their last choice
  $("phone-opt").hidden = !known;
  $("name-opt").hidden = !(known && session.has_name);
  $("email-opt").hidden = !(known && session.email_hint);
  $("email").placeholder = known && session.email_hint ? `Saved: ${session.email_hint}` : "you@example.com";
  if (!$("resume").files[0]) {
    $("dz-sub").textContent = session.resume_name
      ? `On file: ${session.resume_name}${session.resume_uploaded_at ? `, uploaded ${new Date(session.resume_uploaded_at * 1000).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" })}` : ""}. Upload a new one to replace it.`
      : "PDF, DOCX or TXT · up to 5 MB";
  }
}

// ---------- referrals ----------
function renderReferral() {
  const link = session.referral_link || "";
  $("share").hidden = !link;
  $("ref-banner").hidden = Boolean(session.has_profile) || !invitedByFriend();
  if (!link) return;
  $("share-link").value = $("share-link-after").value = link;
  const max = cfg.free_calls_max;
  $("share-text").textContent = `Each friend who has their first call earns you a free call, up to ${max} free calls in total.`
    + (session.referral_bonus ? ` You've earned ${session.referral_bonus} so far.` : "");
  const message = `I've been using Ava, an AI career coach that calls you for a 10-minute career chat or 30 minutes of interview practice. Your first 2 calls are free: ${link}`;
  $("share-wa").href = `https://wa.me/?text=${encodeURIComponent(message)}`;
}

document.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", async () => {
  const input = $(b.dataset.copy);
  try {
    await navigator.clipboard.writeText(input.value);
  } catch (_) {
    input.select();
    document.execCommand("copy");  // older browsers and non-secure contexts
  }
  b.textContent = "Copied ✓";
  setTimeout(() => { b.textContent = "Copy"; }, 2000);
}));

// ---------- screen 1: share your material, then choose ----------
const DETAIL_IDS = ["current_role", "experience", "target_role", "education", "skills", "about"];
const hasDetails = () => DETAIL_IDS.some((id) => $(id).value.trim());
const jdLength = () => $("job_description").value.trim().length;
const minJd = () => cfg?.min_job_description_chars ?? 150;
const hasBackground = () => Boolean($("resume").files[0]) || hasDetails() || Boolean(session.has_profile);

function showScreen(name) {
  $("screen-input").hidden = name !== "input";
  $("screen-call").hidden = name !== "call";
  setStatus($("setup-status"), "");
  const title = $(`screen-${name}`).querySelector(".card-title");
  title.setAttribute("tabindex", "-1");
  title.focus({ preventScroll: true });
  const card = $("setup").getBoundingClientRect();
  if (card.top < 0 || card.top > window.innerHeight * 0.6) $("setup").scrollIntoView({ behavior: "smooth", block: "start" });
}

function selectMode(mode) {
  currentMode = mode;
  $("mode").value = mode;
  const interview = mode === "interview";
  $("mode-pill").textContent = interview ? "🎤 Interview practice" : "🎯 Career coaching";
  $("interview-fields").hidden = !interview;
  // A job description names the role; ask for it only when there isn't one.
  $("iv-role-row").hidden = !interview || jdLength() >= minJd();
  $("call-title").textContent = interview ? "Almost ready for your interview practice" : "Where should Ava call you?";
  $("call-length").textContent = interview ? "about 30 minutes" : "about 10 minutes";
  $("start-btn").querySelector(".btn-label").textContent = startLabel();
  if (interview) {
    const last = session.last_interview || {};
    if (!$("iv_role").value && last.role) $("iv_role").value = last.role;
    if (!$("iv_company").value && last.company) $("iv_company").value = last.company;
    if (last.type && $("iv_type").value === "mixed") $("iv_type").value = last.type;
    if (!$("iv_role").value && $("target_role").value) $("iv_role").value = $("target_role").value;
  }
}

function choose(mode) {
  if (mode === "coaching" && !hasBackground()) {
    return setStatus($("setup-status"), "Upload your resume, or type a few details about yourself, so Ava can coach you.", true);
  }
  selectMode(mode);
  showScreen("call");
  if (mode === "interview" && !$("iv-role-row").hidden && !$("iv_role").value) $("iv_role").focus();
}
document.querySelectorAll("[data-choose]").forEach((b) => b.addEventListener("click", () => choose(b.dataset.choose)));
$("back-to-input").addEventListener("click", () => showScreen("input"));
// Links in posts can point at interview practice: /?mode=interview highlights that button.
if (new URLSearchParams(location.search).get("mode") === "interview") {
  document.querySelector('[data-choose="interview"]').classList.add("suggested");
}

// What must be true before the call is placed: [screen to fix it on, message], or null.
function callProblem() {
  if (currentMode === "coaching" && !hasBackground()) {
    return ["input", "Upload your resume, or type a few details about yourself, so Ava can coach you."];
  }
  if (currentMode === "interview" && $("iv_role").value.trim().length < 2 && jdLength() < minJd()) {
    return ["call", "Tell us the role you're interviewing for, or go back and paste the job description."];
  }
  return null;
}

function renderOnFileNote() {
  const note = $("on-file-note");
  const onFile = session.has_profile && !$("resume").files[0] && !hasDetails();
  note.hidden = !onFile;
  if (!onFile) return;
  const change = Object.assign(document.createElement("button"), {
    type: "button", className: "btn btn-link inline-link", textContent: "Change",
  });
  change.addEventListener("click", () => showScreen("input"));
  note.replaceChildren(`Ava will use ${session.resume_name ? `your resume on file (${session.resume_name})` : "the background you shared before"}. `, change);
}

// Returning users: number, name and email are on file, so show one line instead of the fields.
function renderContact() {
  const known = Boolean(session.phone && session.has_profile && session.has_name && session.email_hint);
  const editing = $("contact-fields").dataset.editing === "1";
  $("contact-fields").hidden = known && !editing;
  $("contact-summary").hidden = !known || editing;
  if (!known || editing) return;
  const change = Object.assign(document.createElement("button"), {
    type: "button", className: "btn btn-link inline-link", textContent: "Change",
  });
  change.addEventListener("click", () => {
    $("contact-fields").dataset.editing = "1";
    renderContact();
    $("phone").focus();
  });
  $("contact-summary").replaceChildren(`📞 Ava will call ${session.phone} and email ${session.email_hint}. `, change);
}

function renderSession() {
  const v = $("verified");
  const plan = $("plan");
  renderOnFile();
  renderReferral();
  $("heard-field").hidden = Boolean(session.has_profile);  // asked once, of new users
  renderOnFileNote();
  renderContact();
  renderScheduledNote();
  if (!session.phone) { v.hidden = true; plan.hidden = true; return; }
  v.hidden = false;
  v.textContent = `✓ ${session.phone} is verified on this device${session.first_name ? ` · welcome back, ${session.first_name}` : ""}`;
  if (!$("phone").value) {
    $("phone").value = session.phone.slice(3);
    $("phone").dataset.autofilled = "session";  // a number from a new resume may replace it
  }
  plan.hidden = false;
  plan.textContent = session.pass_calls_left > 0
    ? `Day pass active · ${session.pass_calls_left} call(s) left`
    : session.free_calls_left > 0
      ? `${session.free_calls_left} free call${session.free_calls_left === 1 ? "" : "s"} left`
      : `Free calls used · invite a friend for another, or a day pass ₹${cfg.day_pass_rupees} for ${cfg.day_pass_calls} calls`;
}

// Resume upload is the main path; typing a few details is the fallback.
function showDetails(on) {
  $("panel-details").hidden = !on;
  $("panel-resume").hidden = on;
  $("toggle-details").setAttribute("aria-expanded", String(on));
  $("toggle-details").textContent = on ? "Have a resume? Upload it instead" : "No resume handy? Type a few details instead";
  if (on) $("current_role").focus();
}
$("toggle-details").addEventListener("click", () => showDetails($("panel-details").hidden));

const dz = $("dropzone");
const AUTOFILL = ["phone", "name", "email"];
// Fields the user typed themselves are never overwritten by a resume.
AUTOFILL.forEach((id) => $(id).addEventListener("input", () => delete $(id).dataset.autofilled));

function autofillNote(text, isError = false) {
  const note = $("autofill-note");
  note.hidden = !text;
  note.textContent = text;
  note.classList.toggle("error", isError);
}

// Read the phone number, name and email from the chosen resume and fill them in.
async function readContacts(file) {
  autofillNote("Reading your resume…");
  const body = new FormData();
  body.append("resume", file);
  try {
    const res = await fetch("/api/resume/parse", { method: "POST", body, credentials: "same-origin" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return autofillNote(data.error || "Couldn't read that file.", true);
    if ($("resume").files[0] !== file) return;  // a newer file was picked meanwhile
    const filled = [];
    for (const id of AUTOFILL) {
      const el = $(id);
      if (!data[id] || (el.value && !el.dataset.autofilled)) continue;
      el.value = data[id];
      el.dataset.autofilled = "1";
      filled.push(id === "phone" ? "phone number" : id);
    }
    // The resume's number differs from the one verified here: show the fields, so the
    // user sees which number Ava will ring. A new number is verified by a code call first.
    const resumePhone = toE164($("phone").value);
    const switched = filled.includes("phone number") && session.phone && resumePhone && resumePhone !== session.phone;
    if (switched || (session.has_profile && filled.length)) {
      $("contact-fields").dataset.editing = "1";
      renderContact();
    }
    if (switched) {
      return autofillNote(`Got it. Your resume has ${resumePhone}, so Ava will call that number. `
        + `We'll check it's yours with a quick code call first. To use ${session.phone} instead, change the number on the next step.`);
    }
    autofillNote(filled.length
      ? `Got it. We've filled in your ${filled.join(", ").replace(/, ([^,]*)$/, " and $1")} for you.`
      : "Got it. You'll add your number and email in a moment.");
  } catch (_) {
    autofillNote("Couldn't read your resume just now. You can still continue.", true);
  }
}

function showFile() {
  const file = $("resume").files[0];
  dz.classList.toggle("has-file", Boolean(file));
  $("dz-title").textContent = file ? `✓ ${file.name}` : "Upload your resume";
  dz.querySelector(".dz-browse").textContent = file ? "Change file" : "Browse files";
  renderOnFileNote();
  if (file) {
    $("dz-sub").textContent = session.resume_name ? "This will replace the resume we have on file." : "Ava will use this resume.";
    readContacts(file);
  } else {
    renderOnFile();
  }
}
$("resume").addEventListener("change", showFile);
["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("drag"); }));
["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("drag"); }));
dz.addEventListener("drop", (e) => {
  const file = e.dataTransfer.files[0];
  if (!file) return;
  const dt = new DataTransfer();
  dt.items.add(file);
  $("resume").files = dt.files;
  showFile();
});

// ---------- job description file ----------
// The file's text goes into the box, so the user can check and edit what Ava will read.
let jdUpload = 0;  // only the latest upload may fill the box

async function readJobDescription(file) {
  const id = ++jdUpload;
  const note = (text, isError = false) => setStatus($("jd-note"), text, isError);
  if (file.size > 5 * 1024 * 1024) return note("That file is too large (max 5 MB).", true);
  note(`Reading ${file.name}…`);
  try {
    const body = new FormData();
    body.append("file", file);
    const res = await fetch("/api/jd/parse", { method: "POST", body, credentials: "same-origin" });
    const data = await res.json().catch(() => ({}));
    if (id !== jdUpload) return;
    if (!res.ok) return note(data.error || "Couldn't read that file. Please paste the text instead.", true);
    $("job_description").value = data.text;
    $("job_description").scrollTop = 0;
    $("jd-browse").textContent = "Change file";
    note(data.truncated ? `✓ ${file.name} · long file: the first part is used, please check it` : `✓ ${file.name} · check the text above`);
    if (!$("screen-call").hidden) selectMode(currentMode);  // the role question may no longer be needed
  } catch (_) {
    if (id === jdUpload) note("Couldn't read that file just now. Please paste the text instead.", true);
  }
}

$("jd_file").addEventListener("change", () => {
  const file = $("jd_file").files[0];
  $("jd_file").value = "";  // so the same file can be chosen again
  if (file) readJobDescription(file);
});
{
  const area = $("job_description");
  const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");  // dragged text still drops normally
  ["dragenter", "dragover"].forEach((ev) => area.addEventListener(ev, (e) => {
    if (hasFiles(e)) { e.preventDefault(); area.classList.add("drag"); }
  }));
  area.addEventListener("dragleave", () => area.classList.remove("drag"));
  area.addEventListener("drop", (e) => {
    area.classList.remove("drag");
    if (!hasFiles(e)) return;
    e.preventDefault();
    if (e.dataTransfer.files[0]) readJobDescription(e.dataTransfer.files[0]);
  });
}

// ---------- call status ----------
function show(status) {
  const [orb, plain] = MESSAGES[status] || MESSAGES.calling;
  const text = status === "completed" && currentMode === "interview"
    ? "Great practice! Your notes, with a model answer for every question, are on their way to your inbox."
    : plain;
  $("orb").className = "orb " + orb;
  setStatus($("call-status"), text, status === "failed" || status === "no_answer");
  const reached = TIMELINE[status] ?? 0;
  [...$("timeline").children].forEach((li, i) => {
    li.classList.toggle("done", i < reached);
    li.classList.toggle("active", i === reached && reached < 3 && !["ended", "no_answer", "failed"].includes(status));
  });
  const done = !["calling", "answered", "in_call"].includes(status);
  $("again").hidden = !done;
  // Ask for a rating once the call is over; if it never connected, ask what happened.
  const missed = ["no_answer", "failed"].includes(status);
  $("rate").hidden = !done || missed;
  $("report").hidden = !missed;
  const q = `call=${encodeURIComponent(currentSid)}`;
  $("report").href = `/feedback?${q}&issue=no_call&source=after_call`;
  document.querySelectorAll("#rate .star").forEach((a) => {
    a.href = `/feedback?${q}&rating=${a.dataset.n}&source=after_call`;
  });
  $("share-after").hidden = !(done && !missed && session.referral_link);
  return done;
}


async function poll(sid) {
  const started = Date.now();
  while (Date.now() - started < POLL_LIMIT_MS) {
    await new Promise((r) => setTimeout(r, POLL_MS));
    try {
      const res = await fetch(`/api/call/${sid}`, { cache: "no-store" });
      if (res.ok && show((await res.json()).status)) return;
    } catch (_) { /* network blip: keep polling */ }
  }
  show("ended");
}

// ---------- steps ----------
async function requestCall() {
  setStatus($("setup-status"), currentMode === "interview" ? "Preparing your interview practice…" : "Preparing your call…");
  const body = new FormData($("setup-form"));
  body.append("attribution", JSON.stringify(getAttribution()));
  const res = await fetch("/api/call", { method: "POST", body, credentials: "same-origin" });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && data.needs_verification) return startOtp();
  if (res.status === 402 && data.payment_required) return startPayment(data.error);
  if (!res.ok) throw new Error(data.error || "Something went wrong. Please try again.");
  if (data.scheduled) {
    setStatus($("setup-status"), "");
    return showBooked(data.scheduled);
  }
  setStatus($("setup-status"), "");
  showPanel("none");
  $("setup").hidden = true;
  $("calling").hidden = false;
  $("calling").scrollIntoView({ behavior: "smooth", block: "center" });
  currentSid = data.sid;
  show("calling");
  poll(data.sid);
}

let confirmCode = null;

async function startOtp() {
  const e164 = toE164($("phone").value);
  if (!e164) throw new Error("Please enter a valid 10-digit Indian mobile number.");
  setStatus($("setup-status"), "Calling you with a verification code…");
  confirmCode = await sendCode(cfg, e164, "recaptcha");
  setStatus($("setup-status"), "");
  $("otp-number").textContent = e164;
  $("otp-code").value = "";
  setStatus($("otp-status"), "");
  showPanel("otp");
  $("otp-code").focus();
}

async function startPayment(message) {
  $("pay-text").textContent = message;
  setStatus($("pay-status"), "");
  showPanel("pay");
}

async function pay() {
  const orderRes = await fetch("/api/pay/order", { method: "POST", credentials: "same-origin" });
  const order = await orderRes.json().catch(() => ({}));
  if (!orderRes.ok) throw new Error(order.error || "Couldn't start the payment.");
  await new Promise((resolve, reject) => {
    const rzp = new window.Razorpay({
      key: order.key_id, order_id: order.order_id, amount: order.amount, currency: order.currency,
      name: "Tell Your Journey", description: `Day pass: up to ${cfg.day_pass_calls} coaching calls with Ava`,
      prefill: order.prefill, theme: { color: "#4f46e5" },
      handler: async (resp) => {
        const res = await fetch("/api/pay/verify", {
          method: "POST", credentials: "same-origin",
          headers: { "Content-Type": "application/json" }, body: JSON.stringify(resp),
        });
        const data = await res.json().catch(() => ({}));
        res.ok ? resolve() : reject(new Error(data.error || "Payment couldn't be verified."));
      },
      modal: { ondismiss: () => reject(new Error("Payment cancelled.")) },
    });
    rzp.on("payment.failed", (e) => reject(new Error(e.error?.description || "Payment failed.")));
    rzp.open();
  });
}

// ---------- events ----------
$("setup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!$("screen-input").hidden) return;  // Enter on the first screen: the user still has to choose
  const button = $("start-btn");
  const problem = callProblem();
  if (problem) {
    showScreen(problem[0]);
    return setStatus($("setup-status"), problem[1], true);
  }
  if (!$("consent").checked) return setStatus($("setup-status"), "Please tick the box to agree, so Ava can call you.", true);
  busy(button, true);
  try {
    // A blank number means "use the one this device already verified".
    if (!$("phone").value.trim() && session.phone) $("phone").value = session.phone.slice(3);
    const e164 = toE164($("phone").value);
    if (!e164) throw new Error("Please enter a valid 10-digit Indian mobile number.");
    if (session.phone !== e164) await startOtp();  // verified numbers skip this
    else await requestCall();
  } catch (err) {
    showPanel("form");
    setStatus($("setup-status"), friendlyOtpError(err), true);
  } finally {
    busy(button, false);
  }
});

$("otp-code").addEventListener("input", (e) => {
  e.target.value = e.target.value.replace(/\D/g, "").slice(0, 6);
  if (e.target.value.length === 6) $("otp-verify").click();
});

$("otp-verify").addEventListener("click", async () => {
  const code = $("otp-code").value.trim();
  if (!/^\d{6}$/.test(code)) return setStatus($("otp-status"), "Please enter the 6-digit code.", true);
  busy($("otp-verify"), true);
  setStatus($("otp-status"), "Verifying…");
  try {
    await confirmCode(code);
    session = await getSession();
    renderSession();
    // Don't ring straight away: the code call may still be on the line, and a second
    // call arriving mid-call confuses people. They start Ava's call when they're ready.
    $("verified-number").textContent = session.phone;
    $("call-now").querySelector(".btn-label").textContent = startLabel();
    $("call-now-hint").hidden = Boolean(Number($("schedule_at").value));  // booking, not calling now
    setStatus($("verified-status"), "");
    showPanel("verified");
    $("call-now").focus();
  } catch (err) {
    setStatus($("otp-status"), friendlyOtpError(err), true);
  } finally {
    busy($("otp-verify"), false);
  }
});

$("call-now").addEventListener("click", async () => {
  busy($("call-now"), true);
  try {
    showPanel("form");
    await requestCall();
  } catch (err) {
    showPanel("form");
    setStatus($("setup-status"), friendlyOtpError(err), true);
  } finally {
    busy($("call-now"), false);
  }
});

$("otp-cancel").addEventListener("click", () => showPanel("form"));

$("pay-button").addEventListener("click", async () => {
  busy($("pay-button"), true);
  try {
    await pay();
    setStatus($("pay-status"), "Payment received. Placing your call…");
    session = await getSession();
    renderSession();
    showPanel("form");
    await requestCall();
  } catch (err) {
    setStatus($("pay-status"), err.message, true);
  } finally {
    busy($("pay-button"), false);
  }
});

$("again").addEventListener("click", async () => {
  $("calling").hidden = true;
  $("setup").hidden = false;
  showPanel("form");
  session = await getSession();
  renderSession();
  showScreen("input");
});

// ---------- scroll reveal ----------
const io = "IntersectionObserver" in window ? new IntersectionObserver((entries) => {
  for (const e of entries) if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); }
}, { threshold: 0.12 }) : null;
document.querySelectorAll(".reveal").forEach((el, i) => {
  el.style.transitionDelay = `${(i % 4) * 70}ms`;
  io ? io.observe(el) : el.classList.add("in");
});

(async () => {
  [cfg, session] = await Promise.all([getConfig(), getSession()]);
  if (cfg.whatsapp_available) {  // only offered when WhatsApp sending is set up
    $("whatsapp-option").hidden = false;
    $("whatsapp").checked = true;
  }
  $("schedule-toggle").hidden = !cfg.scheduling_available;  // shown only when booking is set up
  renderSession();
})();
