/* Form <-> input.json wiring. The server is the authority (same Pydantic contract
   as the pipeline); everything here is instant feedback + faithful JSON building. */

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];
const q = (df) =>
  document.querySelector(`input[data-field="${df}"], select[data-field="${df}"], textarea[data-field="${df}"]`);

/* ---------- dynamic rows ---------- */

const ROW_HTML = {
  features: () => `<input placeholder="feature, plain words">`,
  changelog: () => `<input placeholder="what changed, plain facts (e.g. added dark mode)">`,
  collected: () => `
    <input class="c-data" placeholder="data, e.g. email address">
    <input class="c-purpose" placeholder="purpose, e.g. analytics">
    <label class="radio"><input type="checkbox" class="c-linked"> linked</label>
    <label class="radio"><input type="checkbox" class="c-track"> tracking</label>`,
  // Exact App Privacy declaration — Apple's published data-type + purpose names,
  // pushed to Iris verbatim (privacy.data_types). Server validates the names.
  dtypes: () => `
    <input class="d-type" placeholder="Apple data type, e.g. Photos or Videos">
    <input class="d-purposes" placeholder="Apple purposes, comma-separated, e.g. App Functionality">
    <label class="radio"><input type="checkbox" class="d-linked"> linked</label>
    <label class="radio"><input type="checkbox" class="d-track"> tracking</label>`,
  iaps: () => `
    <input class="p-name" placeholder="name (≤30)" maxlength="30">
    <input class="p-id" placeholder="product id, e.g. com.app.removeads">
    <select class="p-type"><option>NON_CONSUMABLE</option><option>CONSUMABLE</option><option>NON_RENEWING_SUBSCRIPTION</option></select>
    <input class="p-price" placeholder="price, e.g. 2.99" data-re="^\\d+\\.\\d{2}$">`,
  // description and review_screenshot are NOT optional extras: Apple leaves a
  // subscription in MISSING_METADATA without them, and a MISSING_METADATA product
  // cannot be added to a review submission. Omitting them from this row is what
  // made every dashboard-launched deploy halt at submit.
  subs: () => `
    <input class="p-name" placeholder="name (≤30)" maxlength="30">
    <input class="p-id" placeholder="product id">
    <select class="p-period"><option>ONE_WEEK</option><option>ONE_MONTH</option><option>TWO_MONTHS</option><option>THREE_MONTHS</option><option>SIX_MONTHS</option><option>ONE_YEAR</option></select>
    <input class="p-price" placeholder="price, e.g. 4.99" data-re="^\\d+\\.\\d{2}$">
    <input class="p-desc" placeholder="description (≤45) — required by Apple" maxlength="45">
    <input class="p-shot" placeholder="App Review screenshot: absolute path to the paywall page (min 640x920)">`,
  screens: () => `
    <select class="s-type"><option>APP_IPHONE_67</option><option>APP_IPHONE_65</option><option>APP_IPHONE_61</option><option>APP_IPHONE_58</option><option>APP_IPHONE_55</option><option>APP_IPHONE_47</option><option>APP_IPAD_PRO_129</option><option>APP_IPAD_PRO_3GEN_129</option><option>APP_IPAD_PRO_3GEN_11</option><option>APP_IPAD_105</option><option>APP_IPAD_97</option></select>
    <div class="s-up">
      <label class="s-pick">Upload images<input type="file" class="s-upload" accept="image/png,image/jpeg" multiple hidden></label>
      <span class="s-status muted"></span>
    </div>
    <textarea class="s-files" rows="3" placeholder="pick images above, or paste absolute file paths (one per line)"></textarea>`,
};

function addRow(list, fill) {
  const row = document.createElement("div");
  row.className = "row";
  row.innerHTML = ROW_HTML[list]() + `<button type="button" class="del" title="remove">×</button>`;
  row.querySelector(".del").onclick = () => row.remove();
  $(`#list-${list}`).appendChild(row);
  if (fill) fill(row);
  return row;
}

$$("button.add").forEach((b) => (b.onclick = () => addRow(b.dataset.list)));

/* ---------- screenshot upload (local file -> server path) ---------- */

const fileToB64 = (file) => new Promise((res, rej) => {
  const r = new FileReader();
  r.onload = () => res(String(r.result).split(",")[1]);   // strip the data: prefix
  r.onerror = rej;
  r.readAsDataURL(file);
});
const imgDims = (file) => new Promise((res) => {
  const i = new Image();
  i.onload = () => res(`${i.naturalWidth}×${i.naturalHeight}`);
  i.onerror = () => res("?×?");
  i.src = URL.createObjectURL(file);
});

// Delegated so it works for every screenshot row, including ones added later.
// Uploads the picked images to /api/screenshots, appends the saved server paths
// into this row's files box (deploy reads those paths verbatim), and reports the
// pixel size of each so a wrong-size shot is visible before a deploy, not after.
document.addEventListener("change", async (e) => {
  const el = e.target;
  if (!el.classList || !el.classList.contains("s-upload")) return;
  const files = [...el.files];
  el.value = "";                                   // allow re-picking the same file
  if (!files.length) return;
  const row = el.closest(".row");
  const status = row.querySelector(".s-status");
  const ta = row.querySelector(".s-files");
  status.textContent = `Uploading ${files.length} image(s)…`;
  try {
    const dims = await Promise.all(files.map(async (f) => `${f.name} ${await imgDims(f)}`));
    const items = await Promise.all(files.map(async (f) => ({ name: f.name, b64: await fileToB64(f) })));
    const d = await post("/api/screenshots", { items });
    const paths = (d.files || []).map((f) => f.path);
    if (paths.length) ta.value = [ta.value.trim(), ...paths].filter(Boolean).join("\n");
    const errMsg = (d.errors || []).map((x) => `${x.name || "file"}: ${x.message}`).join("; ");
    status.textContent = [paths.length ? `Added ${paths.length} — ${dims.join(", ")}` : "",
      errMsg ? `⚠ ${errMsg}` : ""].filter(Boolean).join(" · ");
  } catch (err) {
    status.textContent = `Upload failed: ${err.message || err}`;
  }
});

/* ---------- UI toggles ---------- */

$("#demo-required").addEventListener("change", (e) =>
  $("#demo-fields").classList.toggle("hidden", !e.target.checked));
$("#release-type").addEventListener("change", (e) =>
  $("#sched-date").classList.toggle("hidden", e.target.value !== "SCHEDULED"));
$("#price-on").addEventListener("change", (e) =>
  $("#price-fields").classList.toggle("hidden", !e.target.checked));
// all-territories is the default; typing a subset is what turns it off (the two
// are mutually exclusive server-side, so never submit both).
$("#territories").addEventListener("input", (e) =>
  ($("#all-terr").checked = !e.target.value.trim()));

/* ---------- instant format checks (server stays the authority) ---------- */

document.addEventListener("input", (e) => {
  const el = e.target;
  if (!el.dataset || !el.dataset.re) return;
  const ok = new RegExp(el.dataset.re).test(el.value.trim());
  el.classList.toggle("invalid", !ok);
  const msg = el.closest("label, div")?.querySelector(".field-msg");
  if (msg) msg.textContent = ok ? "" : "invalid format";
});

/* ---------- build input.json from the form ---------- */

const csv = (s) => s.split(",").map((x) => x.trim()).filter(Boolean);
const rows = (list) => $$(`#list-${list} .row`);

function buildInput() {
  const v = (df) => (q(df) ? q(df).value.trim() : "");
  const c = (df) => !!q(df)?.checked;
  const radio = (name) => document.querySelector(`input[name="${name}"]:checked`)?.value;

  const input = {
    app: {
      bundle_id: v("app.bundle_id"),
      primary_category: v("app.primary_category"), version_string: v("app.version_string"),
      copyright: v("app.copyright"), primary_locale: v("app.primary_locale"),
      platform: v("app.platform"), name: v("app.name"),
    },
    concept: {
      pitch: v("concept.pitch"), audience: v("concept.audience"), tone: v("concept.tone"),
      features: [], changelog: [],
    },
    legal: { dsa_trader_status_confirmed: $("#dsa").checked },
    urls: {
      marketing_url: v("urls.marketing_url"), support_url: v("urls.support_url"),
      privacy_policy_url: v("urls.privacy_policy_url"),
      privacy_choices_url: v("urls.privacy_choices_url"),
    },
    privacy: { collects_data: c("privacy.collects_data"), collected: [], data_types: [] },
    review: {
      contact_first_name: v("review.contact_first_name"),
      contact_last_name: v("review.contact_last_name"),
      contact_email: v("review.contact_email"), contact_phone: v("review.contact_phone"),
      demo_account_required: c("review.demo_account_required"),
      demo_account_name: v("review.demo_account_name"),
      demo_account_password: v("review.demo_account_password"),
    },
    deploy: { manual_submit: c("deploy.manual_submit"), skip_session: c("deploy.skip_session") },
    release: { release_type: v("release.release_type") },
    availability: {
      all_territories: c("availability.all_territories"),
      territories: csv($("#territories").value.toUpperCase()),
    },
    monetization: {
      subscription_plans: csv($("#sub-plans").value),
      one_time_purchases: csv($("#otp").value),
      terms_url: v("monetization.terms_url"), privacy_url: v("monetization.privacy_url"),
    },
  };

  const ua = v("app.user_access");
  if (ua) input.app.user_access = ua;

  // Legal radios: omit an unanswered key entirely, so the contract's own
  // "Field required" hard-block fires — never a silent default.
  const enc = radio("legal.uses_non_exempt_encryption");
  if (enc !== undefined) input.legal.uses_non_exempt_encryption = enc === "true";
  const cr = radio("legal.content_rights_declaration");
  if (cr !== undefined) input.legal.content_rights_declaration = cr;

  // Dynamic rows — data-field is assigned by index here so server errors like
  // "products.subscriptions.0.price" land back on the exact row input.
  rows("features").forEach((r, i) => {
    const el = r.querySelector("input");
    el.dataset.field = `concept.features.${i}`;
    if (el.value.trim()) input.concept.features.push(el.value.trim());
  });
  rows("changelog").forEach((r, i) => {
    const el = r.querySelector("input");
    el.dataset.field = `concept.changelog.${i}`;
    if (el.value.trim()) input.concept.changelog.push(el.value.trim());
  });
  rows("collected").forEach((r, i) => {
    ["data", "purpose"].forEach((k) =>
      (r.querySelector(`.c-${k}`).dataset.field = `privacy.collected.${i}.${k}`));
    input.privacy.collected.push({
      data: r.querySelector(".c-data").value.trim(),
      purpose: r.querySelector(".c-purpose").value.trim(),
      linked_to_user: r.querySelector(".c-linked").checked,
      used_for_tracking: r.querySelector(".c-track").checked,
    });
  });
  rows("dtypes").forEach((r, i) => {
    r.querySelector(".d-type").dataset.field = `privacy.data_types.${i}.data_type`;
    r.querySelector(".d-purposes").dataset.field = `privacy.data_types.${i}.purposes`;
    input.privacy.data_types.push({
      data_type: r.querySelector(".d-type").value.trim(),
      purposes: csv(r.querySelector(".d-purposes").value),
      linked_to_identity: r.querySelector(".d-linked").checked,
      used_for_tracking: r.querySelector(".d-track").checked,
    });
  });

  if (v("release.release_type") === "SCHEDULED") {
    const d = v("release.scheduled_release_date");
    if (d) input.release.scheduled_release_date = d;
  }

  if ($("#price-on").checked) {
    input.price = {
      base_territory: v("price.base_territory"),
      amount: v("price.amount"), currency: v("price.currency"),
    };
  }

  const iaps = rows("iaps").map((r, i) => {
    ["name", "id", "type", "price"].forEach((k) =>
      (r.querySelector(`.p-${k}`).dataset.field =
        `products.in_app_purchases.${i}.${k === "id" ? "product_id" : k}`));
    return {
      name: r.querySelector(".p-name").value.trim(),
      product_id: r.querySelector(".p-id").value.trim(),
      type: r.querySelector(".p-type").value,
      price: r.querySelector(".p-price").value.trim(),
    };
  });
  const SUB_FIELD = { id: "product_id", desc: "description", shot: "review_screenshot" };
  const subs = rows("subs").map((r, i) => {
    ["name", "id", "period", "price", "desc", "shot"].forEach((k) =>
      (r.querySelector(`.p-${k}`).dataset.field =
        `products.subscriptions.${i}.${SUB_FIELD[k] || k}`));
    const sub = {
      name: r.querySelector(".p-name").value.trim(),
      product_id: r.querySelector(".p-id").value.trim(),
      period: r.querySelector(".p-period").value,
      price: r.querySelector(".p-price").value.trim(),
    };
    // Sent only when filled. The model defaults both to "", and an empty string
    // for review_screenshot would trip the validator's file-exists check.
    const desc = r.querySelector(".p-desc").value.trim();
    const shot = r.querySelector(".p-shot").value.trim();
    if (desc) sub.description = desc;
    if (shot) sub.review_screenshot = shot;
    return sub;
  });
  const group = v("products.subscription_group");
  if (iaps.length || subs.length || group) {
    input.products = {
      base_territory: v("products.base_territory") || "USA",
      in_app_purchases: iaps, subscription_group: group, subscriptions: subs,
    };
    // Without a group display name Apple holds the WHOLE group incomplete, which
    // keeps every subscription in it MISSING_METADATA however complete each one is.
    const groupName = v("products.subscription_group_name");
    if (groupName) input.products.subscription_group_name = groupName;
  }

  const screens = rows("screens").map((r, i) => {
    r.querySelector(".s-files").dataset.field = `media.screenshots.${i}.files`;
    r.querySelector(".s-type").dataset.field = `media.screenshots.${i}.display_type`;
    return {
      display_type: r.querySelector(".s-type").value,
      files: r.querySelector(".s-files").value.split("\n").map((x) => x.trim()).filter(Boolean),
    };
  });
  if (screens.some((s) => s.files.length)) input.media = { screenshots: screens };

  return input;
}

/* ---------- error display ---------- */

function clearErrors() {
  $$(".invalid").forEach((e) => e.classList.remove("invalid"));
  $$(".field-msg").forEach((e) => (e.textContent = ""));
  $("#global-errors").classList.add("hidden");
  $("#result-banner").classList.add("hidden");
}

function anchorFor(field) {
  let f = field;
  while (f) {
    const el = document.querySelector(`[data-field="${CSS.escape(f)}"]`);
    if (el) return el;
    const i = f.lastIndexOf(".");
    if (i < 0) break;
    f = f.slice(0, i);
  }
  return null;
}

function showErrors(errors) {
  const unmatched = [];
  let first = null;
  for (const err of errors) {
    const el = err.field && anchorFor(err.field);
    if (!el) { unmatched.push(err); continue; }
    first = first || el;
    const d = el.closest("details");
    if (d) d.open = true;
    if (el.matches("input, select, textarea")) el.classList.add("invalid");
    const msg = (el.matches("input, select, textarea")
      ? el.closest("label, div[data-field], .row")
      : el)?.querySelector(".field-msg");
    if (msg) msg.textContent = msg.textContent
      ? `${msg.textContent}; ${err.message}` : err.message;
    else unmatched.push(err);
  }
  if (unmatched.length) {
    const box = $("#global-errors");
    box.className = "banner err";
    box.innerHTML = `<strong>Blocked:</strong><ul>` + unmatched.map((e) =>
      `<li>${e.field ? `<code>${e.field}</code> — ` : ""}${e.message}</li>`).join("") + `</ul>`;
  }
  banner(`Validation failed — ${errors.length} issue(s). Fix the highlighted fields.`, "err");
  (first || $("#global-errors")).scrollIntoView({ behavior: "smooth", block: "center" });
}

function banner(html, cls) {
  const b = $("#result-banner");
  b.className = `banner ${cls}`;
  b.innerHTML = html;
}

/* ---------- modal ---------- */

const ICONS = { ok: "✓", err: "!", info: "i" };

function modal(kind, title, bodyHtml) {
  const box = $("#modal-backdrop").querySelector(".modal");
  box.className = `modal ${kind}`;
  $("#modal-icon").textContent = ICONS[kind] || "i";
  $("#modal-title").textContent = title;
  $("#modal-body").innerHTML = bodyHtml;
  $("#modal-backdrop").classList.remove("hidden");
  $("#modal-ok").focus();
}

function closeModal() { $("#modal-backdrop").classList.add("hidden"); }

$("#modal-ok").onclick = closeModal;
$("#modal-backdrop").addEventListener("click", (e) => {
  if (e.target.id === "modal-backdrop") closeModal();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#modal-backdrop").classList.contains("hidden")) closeModal();
});

const esc = (s) => String(s).replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
const dl = (pairs) => "<dl>" + pairs
  .filter(([, v]) => v !== undefined && v !== null && v !== "")
  .map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("") + "</dl>";

// How many actual values the contract just checked — a real count, not a vibe.
function countLeaves(o) {
  let n = 0;
  (function walk(v) {
    if (Array.isArray(v)) v.forEach(walk);
    else if (v && typeof v === "object") Object.values(v).forEach(walk);
    else n++;
  })(o);
  return n;
}

/* ---------- validate & deploy ---------- */

async function post(url, payload) {
  const res = await fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return res.json();
}

// An untouched form fails on exactly four fields — version_string, pitch and the
// two legal radios — because every other required field is a <select> carrying a
// default. That list reads like a broken document rather than "you have not loaded
// anything yet", so the empty case is named for what it is.
function formIsEmpty(input) {
  return !input.app.bundle_id && !input.app.name
    && !input.concept.pitch && !input.app.version_string;
}

function warnEmptyForm() {
  banner("The form is empty — nothing has been loaded into it yet.", "err");
  modal("err", "Nothing to validate", `<p>The form has no app document in it.</p>` +
    `<p class="note">Fill in the fields, or paste an <code>input.json</code> into
      <strong>Data Import</strong> and press <strong>Load into Form</strong> — or import an
      App Store Connect console export from the Operations panel.</p>`);
}

$("#btn-validate").onclick = async () => {
  clearErrors();
  const input = buildInput();
  if (formIsEmpty(input)) return warnEmptyForm();
  const d = await post("/api/validate", { input });
  if (d.ok) {
    banner("✓ All inputs valid — this passes the pipeline's own front gate.", "ok");
    modal("ok", "Data validated", dl([
      ["App", `<code>${esc(input.app.bundle_id)}</code> v${esc(input.app.version_string)}`],
      ["Name", esc(input.app.name || "— (existing app)")],
      ["Checked", `${countLeaves(input)} values across ${Object.keys(input).length} sections`],
      ["Schema gate", "PipelineInput contract — passed"],
      ["Semantic gate", "validate_input() hard-blocks — passed"],
    ]) + `<p class="note">This is the same gate <code>run_pipeline.py</code> runs, so it will not
      be rejected at input. Nothing has been sent to Apple and no process was started.</p>`);
  } else {
    showErrors(d.errors);
    modal("err", `Validation failed — ${d.errors.length} issue${d.errors.length > 1 ? "s" : ""}`,
      "<ul>" + d.errors.slice(0, 10).map((e) =>
        `<li>${e.field ? `<code>${esc(e.field)}</code> — ` : ""}${esc(e.message)}</li>`).join("") +
      "</ul>" + (d.errors.length > 10 ? `<p class="note">+ ${d.errors.length - 10} more.</p>` : "") +
      `<p class="note">Every field above is highlighted in red in the form. Nothing was started.</p>`);
  }
};

$("#btn-deploy").onclick = async () => {
  clearErrors();
  const btn = $("#btn-deploy");
  btn.disabled = true;
  try {
    const input = buildInput();
    if (formIsEmpty(input)) { warnEmptyForm(); return; }
    const d = await post("/api/submit", { input, mode: $("#mode").value });

    if (!d.ok) {
      if (d.errors && d.stage === "validation") {
        showErrors(d.errors);
        modal("err", `Validation failed — ${d.errors.length} issue${d.errors.length > 1 ? "s" : ""}`,
          "<ul>" + d.errors.slice(0, 10).map((e) =>
            `<li>${e.field ? `<code>${esc(e.field)}</code> — ` : ""}${esc(e.message)}</li>`).join("") +
          "</ul>" + `<p class="note">Nothing was sent to Apple and no process was started.
            Fix the highlighted fields and hit Validate &amp; Deploy again.</p>`);
      } else {
        const detail = (d.errors || []).map((e) => esc(e.message)).join("; ");
        const where = d.stage === "asc-config" ? "App Store Connect credentials"
          : d.stage === "asc-check" ? "App Store Connect lookup" : (d.stage || "submit");
        banner(`<strong>Blocked at ${where}:</strong> ${detail}`, "err");
        modal("err", `Blocked at ${where}`, `<p>${detail}</p>` +
          `<p class="note">Input passed validation, but the deployment was not started.
            No pipeline process is running.</p>`);
      }
      return;
    }

    const asc = d.asc ? `<div class="asc">App Store Connect: ${d.asc.description}` +
      (d.asc.app_id ? ` (app id ${d.asc.app_id})` : "") + `</div>` : "";
    banner(`✓ <strong>Data validated.</strong> ${d.message}${asc}`, "ok");

    if (!d.started) {
      // Validated, but there is nothing to run (version already submitted / live).
      modal("info", "Data validated — nothing to deploy", dl([
        ["App", `<code>${esc(input.app.bundle_id)}</code> v${esc(input.app.version_string)}`],
        ["App Store Connect", esc(d.asc?.description || "")],
        ["App id", esc(d.asc?.app_id || "—")],
      ]) + `<p class="note">${esc(d.message)} No process was started.</p>`);
      return;
    }

    const MODE_TEXT = {
      full: "Full — deploy then submit to App Review",
      deploy: "Deploy only — stops at the manual submit gate",
      "dry-run": "Dry run — manufacture + shape, no Apple contact",
    };
    modal("ok", "Data validated — deployment started", dl([
      ["App", `<code>${esc(d.bundle_id)}</code> v${esc(d.version)}`],
      ["Validation", "Schema + semantic gates passed"],
      ["App Store Connect", esc(d.asc?.description || "not checked (dry run)")],
      ["Mode", esc(MODE_TEXT[d.mode] || d.mode)],
      ["Backend process", `running — PID ${d.pid}`],
      ["Run id", `<code>${esc(d.run_id)}</code>`],
    ]) + `<div class="mono">$ ${esc(d.cmd)}</div>` +
      `<p class="note">The pipeline is running in the background now. Close this and watch the
        <strong>Deployment run</strong> panel below — it shows each stage as the process reaches it,
        with the live log. Log file: <code>${esc(d.log)}</code></p>`);
    watchRun(d.run_id, $(".actions"));   // deploy launched here -> panel below it
    if (typeof loadHistory === "function") loadHistory();
  } finally {
    btn.disabled = false;
  }
};

/* ---------- run status ---------- */

// Stage markers are the pipeline's OWN log lines (run_pipeline.py / orchestrator),
// so this tracker reflects what the backend process actually did — nothing inferred.
const STAGES = [
  { re: /input valid:/, label: "Input validated (front gate)" },
  { re: /App Store Connect: /, label: "ASC checked — app/version assessed" },
  { re: /manufacture ok:/, label: "Listing manufactured (Agent-1 + Agent-3)" },
  { re: /submission stored:/, label: "Submission JSON stored to output/" },
  { re: /deploy ok:/, label: "Deployed — pushed to App Store Connect" },
  { re: /review submission created:|already submitted/, label: "Submitted to App Review" },
];
// A run reports failure two ways: the pipeline's own log markers (HALT / BLOCKED /
// ERROR / FAILED), or an uncaught exception — whose diagnosis is the LAST line of
// the traceback, e.g. "asc_pipeline...AscApiError: ASC API 409: The attribute
// 'name' is invalid". That line matches neither uppercase ERROR nor HALT, so it
// needs its own pattern; the "Traceback (most recent call last):" header and the
// indented frame lines are dropped because they diagnose nothing.
const FAIL_RE = /\b(HALT|BLOCKED|ERROR|FAILED)\b/;
const EXC_RE = /^[A-Za-z_][\w.]*(?:Error|Exception|Halt|Blocked)\b.*:/;
const GATE_RE = /MANUAL SUBMIT GATE/;

function failureLines(log) {
  const out = [];
  for (const raw of log.split("\n")) {
    if (/^\s/.test(raw) || /^Traceback \(most recent/.test(raw)) continue;
    if (FAIL_RE.test(raw) || EXC_RE.test(raw)) out.push(raw.trim());
  }
  // Never show an empty box on a failed run — fall back to the tail of the log.
  if (!out.length) out.push(...log.split("\n").filter((l) => l.trim()).slice(-3));
  return out;
}

function renderStages(log, running, exitCode) {
  const done = STAGES.map((s) => s.re.test(log));
  const current = done.indexOf(false);
  $("#run-stages").innerHTML = STAGES.map((s, i) => {
    let cls = "pending", icon = `<span style="opacity:.3">${i + 1}</span>`;
    if (done[i]) { cls = "done"; icon = "✓"; }
    else if (running && i === current) { cls = "running"; icon = "●"; }
    return `<div class="stage-step ${cls}"><div class="stage-node">${icon}</div><div class="stage-label">${s.label}</div></div>`;
  }).join("");

  const errLines = failureLines(log);
  const errBox = $("#run-errors");
  if (!running && exitCode !== 0 && errLines.length) {
    errBox.className = "banner err";
    errBox.innerHTML = "<strong>Backend reported:</strong><ul>" +
      errLines.slice(-8).map((l) => `<li><code>${l.replace(/</g, "&lt;")}</code></li>`).join("") + "</ul>";
  } else if (GATE_RE.test(log)) {
    errBox.className = "banner ok";
    errBox.textContent = "Deployed and stopped at the manual submit gate. Press “Submit to App Review” above to submit this exact build — no re-deploy needed.";
  } else {
    errBox.className = "hidden";
  }
}

// The reconcile diff: what the deploy actually changed on App Store Connect vs
// skipped as already-correct. Sourced from the reconcile/guard log lines, so the
// operator sees the live diff (esp. on a resume) without reading the raw log.
const CHANGE_RE = /(?:reconcile [\w]+\/[\w.$-]+: updating .+|price: updating .+|availability: updating .+|product .+: (?:created|setting price|created concurrently).*)$/;
const SKIP_RE = /(?:reconcile [\w]+\/[\w.$-]+: skipped .+|price: skipped .+|availability: skipped .+|product .+: (?:skipped create|price skipped).*)$/;
const PRIVACY_SUM_RE = /privacy: \d+ records unchanged, \d+ deleted, \d+ created/;

function renderChanges(log) {
  const box = $("#run-changes");
  if (!box) return;
  const lines = log.split("\n");
  const changed = [], privacy = [];
  let skipped = 0;
  for (const l of lines) {
    const m = CHANGE_RE.exec(l);
    if (m) { changed.push(m[0]); continue; }
    if (SKIP_RE.test(l)) { skipped++; continue; }
    const p = PRIVACY_SUM_RE.exec(l);
    if (p) privacy.push(p[0]);
  }
  if (!changed.length && !skipped && !privacy.length) { box.className = "hidden"; return; }
  box.className = "changes";
  const head = `<strong>Changes on App Store Connect:</strong> ` +
    `${changed.length} updated · ${skipped} skipped (unchanged)`;
  const list = [...changed.slice(-20), ...privacy]
    .map((l) => `<li><code>${esc(l)}</code></li>`).join("");
  box.innerHTML = head + (list ? `<ul>${list}</ul>` : "");
}

// Apple's own caps, so an over-long field is visible here rather than at push time.
const FIELD_CAPS = { name: 30, subtitle: 30, keywords: 100 };
const ASO_BYTES_RE = /agent1_content: .*keywords=(\d+)\/(\d+) bytes/;

// The three fields Agent-1 writes. Without this the operator's only view of
// what it chose is the raw log or the submission file on disk.
function renderListing(listing, log) {
  const box = $("#run-listing");
  if (!listing) { box.className = "hidden"; return; }
  const spend = ASO_BYTES_RE.exec(log);
  const note = spend
    ? `Agent-1 wrote these — keyword field ${spend[1]}/${spend[2]} bytes.`
    : "Agent-1 wrote these.";
  box.className = "banner ok";
  box.innerHTML = "<strong>App Store listing produced</strong>" +
    `<div class="muted">${note}</div><ul>` +
    Object.entries(listing).map(([field, v]) => {
      const cap = FIELD_CAPS[field];
      const used = field === "keywords" ? v.bytes : v.chars;
      const unit = field === "keywords" ? "bytes" : "chars";
      const over = used > cap ? ' class="err"' : "";
      return `<li><strong>${field}</strong> <span${over}>(${used}/${cap} ${unit})</span><br>` +
             `<code>${(v.text || "(empty)").replace(/</g, "&lt;")}</code></li>`;
    }).join("") + "</ul>";
}

const fmtElapsed = (s) => s == null ? "" :
  ` · elapsed ${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;

let currentRunId = null;
let submittableRunId = null;   // a finished, deployed-but-not-submitted run

// Deployed and sitting at the manual gate, not yet submitted → the "Submit to
// App Review" button can finish it without a re-deploy.
const DEPLOYED_RE = /deploy ok: job=/;
const SUBMITTED_RE = /review submission created:|already submitted/;

async function watchRun(runId, anchor) {
  currentRunId = runId;
  const panel = $("#run-panel");
  // Show the live panel directly under the section it was launched from: after
  // the deploy action for a deploy, after the resume section for a resume, after
  // history when reopened there.
  if (anchor && anchor.parentNode) anchor.after(panel);
  panel.classList.remove("hidden");
  const stopBtn = $("#btn-stop");
  const submitBtn = $("#btn-submit-review");
  if (stopBtn) stopBtn.classList.remove("hidden");
  if (submitBtn) submitBtn.classList.add("hidden");
  const tick = async () => {
    const d = await (await fetch(`/api/runs/${runId}`)).json();
    if (!d.ok) return;
    const cls = d.running ? "running" : d.exit_code === 0 ? "done" : "failed";
    // Resume runs carry a job_id, not bundle_id/version; deploy runs the reverse.
    const label = d.run.mode === "resume"
      ? `<code>${esc(d.run.job_id || runId)}</code>`
      : `<code>${esc(d.run.bundle_id || "?")}</code> v${esc(d.run.version || "?")}`;
    $("#run-status").innerHTML =
      `<span class="${cls}">● ${esc(d.status)}</span> — ${label} · mode ${esc(d.run.mode || "")}` +
      ` · pid ${esc(d.run.pid)} · started ${esc(d.run.started_at || "")}${fmtElapsed(d.elapsed_s)}`;
    $("#run-cmd").textContent = `$ ${d.run.cmd || ""}`;
    const log = d.log_tail || "";
    renderStages(log, d.running, d.exit_code);
    renderChanges(log);
    renderListing(d.listing, log);
    const logEl = $("#run-log");
    const atBottom = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 40;
    logEl.textContent = log || "(backend started — waiting for first log line)";
    if (atBottom) logEl.scrollTop = logEl.scrollHeight;
    if (d.running) {
      setTimeout(tick, 2000);
    } else {
      if (stopBtn) stopBtn.classList.add("hidden");
      const canSubmit = DEPLOYED_RE.test(log) && !SUBMITTED_RE.test(log);
      submittableRunId = canSubmit ? runId : null;
      if (submitBtn) submitBtn.classList.toggle("hidden", !canSubmit);
      currentRunId = null;
    }
  };
  tick();
  $("#run-panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

/* ---------- import / export ---------- */

function setV(df, value) {
  const el = q(df);
  if (!el) return;
  if (el.type === "checkbox") el.checked = !!value;
  else el.value = value ?? "";
}

function importInput(o) {
  ["features", "changelog", "collected", "iaps", "subs", "screens"]
    .forEach((l) => ($(`#list-${l}`).innerHTML = ""));

  for (const [sec, obj] of Object.entries(o)) {
    if (typeof obj !== "object" || obj === null || Array.isArray(obj)) continue;
    for (const [k, val] of Object.entries(obj)) {
      if (typeof val !== "object" || val === null) setV(`${sec}.${k}`, val);
    }
  }
  if (o.legal) {
    for (const name of ["uses_non_exempt_encryption", "content_rights_declaration"]) {
      const val = o.legal[name];
      if (val === undefined) continue;
      const r = document.querySelector(`input[name="legal.${name}"][value="${val}"]`);
      if (r) r.checked = true;
    }
    // DSA trader status is account-level and defaults to confirmed; an input that
    // omits the key must stay checked (the model default), not fall to unchecked.
    $("#dsa").checked = o.legal.dsa_trader_status_confirmed !== false;
  }
  (o.concept?.features || []).forEach((f) =>
    addRow("features", (r) => (r.querySelector("input").value = f)));
  (o.concept?.changelog || []).forEach((f) =>
    addRow("changelog", (r) => (r.querySelector("input").value = f)));
  (o.privacy?.collected || []).forEach((it) => addRow("collected", (r) => {
    r.querySelector(".c-data").value = it.data || "";
    r.querySelector(".c-purpose").value = it.purpose || "";
    r.querySelector(".c-linked").checked = !!it.linked_to_user;
    r.querySelector(".c-track").checked = !!it.used_for_tracking;
  }));
  (o.privacy?.data_types || []).forEach((it) => addRow("dtypes", (r) => {
    r.querySelector(".d-type").value = it.data_type || "";
    r.querySelector(".d-purposes").value = (it.purposes || []).join(", ");
    r.querySelector(".d-linked").checked = !!it.linked_to_identity;
    r.querySelector(".d-track").checked = !!it.used_for_tracking;
  }));
  (o.products?.in_app_purchases || []).forEach((p) => addRow("iaps", (r) => {
    r.querySelector(".p-name").value = p.name || "";
    r.querySelector(".p-id").value = p.product_id || "";
    r.querySelector(".p-type").value = p.type || "NON_CONSUMABLE";
    r.querySelector(".p-price").value = p.price || "";
  }));
  (o.products?.subscriptions || []).forEach((p) => addRow("subs", (r) => {
    r.querySelector(".p-name").value = p.name || "";
    r.querySelector(".p-id").value = p.product_id || "";
    r.querySelector(".p-period").value = p.period || "ONE_MONTH";
    r.querySelector(".p-price").value = p.price || "";
    // Must round-trip, or importing a complete example and pressing deploy
    // silently ships a subscription Apple will hold at MISSING_METADATA.
    r.querySelector(".p-desc").value = p.description || "";
    r.querySelector(".p-shot").value = p.review_screenshot || "";
  }));
  (o.media?.screenshots || []).forEach((s) => addRow("screens", (r) => {
    r.querySelector(".s-type").value = s.display_type || "APP_IPHONE_65";
    r.querySelector(".s-files").value = (s.files || []).join("\n");
  }));

  // The box is derived, never loaded: all_territories is the model default, so
  // only an explicit subset turns it off (same rule as #dsa above).
  $("#territories").value = (o.availability?.territories || []).join(", ");
  $("#all-terr").checked = !(o.availability?.territories || []).length;
  $("#sub-plans").value = (o.monetization?.subscription_plans || []).join(", ");
  $("#otp").value = (o.monetization?.one_time_purchases || []).join(", ");

  $("#price-on").checked = !!o.price;
  $("#price-fields").classList.toggle("hidden", !o.price);
  if (o.price) ["base_territory", "amount", "currency"].forEach((k) =>
    setV(`price.${k}`, o.price[k]));

  $("#demo-fields").classList.toggle("hidden", !o.review?.demo_account_required);
  $("#sched-date").classList.toggle("hidden", o.release?.release_type !== "SCHEDULED");

  // Exactly what landed in the form, counted from the loaded document.
  return {
    bundle_id: o.app?.bundle_id || "",
    version: o.app?.version_string || "",
    name: o.app?.name || "",
    sections: Object.keys(o).length,
    values: countLeaves(o),
    features: (o.concept?.features || []).length,
    changelog: (o.concept?.changelog || []).length,
    collected: (o.privacy?.collected || []).length,
    data_types: (o.privacy?.data_types || []).length,
    iaps: (o.products?.in_app_purchases || []).length,
    subs: (o.products?.subscriptions || []).length,
    shots: (o.media?.screenshots || []).reduce((n, s) => n + (s.files || []).length, 0),
  };
}

// Loading a document into the form and reporting what landed. Shared by the
// example picker and the paste box so both report identically.
function loadIntoForm(parsed, sourceLabel) {
  let s;
  try {
    s = importInput(parsed);
  } catch (e) {
    // Without this the form silently keeps its blank defaults and the next
    // Validate reports the same four "required" fields with no hint that the
    // load itself failed.
    banner(`Could not load ${sourceLabel}: ${e.message}`, "err");
    modal("err", "Load failed", `<p>${esc(e.message)}</p>` +
      `<p class="note">The form may be partly filled — re-load or clear it before validating.</p>`);
    return null;
  }
  const rows = [
    ["App", s.bundle_id ? `<code>${esc(s.bundle_id)}</code> v${esc(s.version || "?")}` : "— none in file —"],
    ["Name", esc(s.name || "— (existing app)")],
    ["Loaded", `${s.values} values across ${s.sections} sections`],
  ];
  const lists = [[s.features, "features"], [s.changelog, "changelog entries"],
    [s.collected, "privacy items"], [s.data_types, "exact privacy declarations"],
    [s.iaps, "in-app purchases"],
    [s.subs, "subscriptions"], [s.shots, "screenshots"]]
    .filter(([n]) => n > 0).map(([n, label]) => `${n} ${label}`);
  if (lists.length) rows.push(["Rows", lists.join(", ")]);

  banner(`✓ Accepted — ${s.values} values loaded into the form.`, "ok");
  modal("ok", `Accepted — ${sourceLabel} loaded into the form`, dl(rows) +
    `<p class="note">The form now holds this document. Nothing has been validated or started yet —
      review the fields, then hit <strong>Validate</strong> or <strong>Validate &amp; Deploy</strong>.</p>`);
  return s;
}

$("#btn-import").onclick = () => {
  clearErrors();
  let parsed;
  try {
    parsed = JSON.parse($("#import-json").value);
  } catch (e) {
    banner(`Could not parse JSON: ${e.message}`, "err");
    modal("err", "Not valid JSON", `<p>${esc(e.message)}</p>` +
      `<p class="note">Nothing was loaded — the form is unchanged.</p>`);
    return;
  }
  loadIntoForm(parsed, "pasted JSON");
};

$("#btn-export").onclick = () => {
  const pre = $("#export-json");
  pre.textContent = JSON.stringify(buildInput(), null, 2);
  pre.classList.remove("hidden");
};

/* ═══════════════════════════════════════════
   Theme toggle
   ═══════════════════════════════════════════ */
(function initTheme() {
  const saved = localStorage.getItem("asc-theme");
  if (saved) document.documentElement.setAttribute("data-theme", saved);
})();

function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme");
  const next = current === "dark" ? "light" : "dark";
  if (next === "light") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("asc-theme", next === "light" ? "" : next);
}
const themeBtn = $("#theme-toggle");
if (themeBtn) themeBtn.onclick = toggleTheme;
const themeBtn2 = $("#theme-toggle-topbar");
if (themeBtn2) themeBtn2.onclick = toggleTheme;

/* ═══════════════════════════════════════════
   Sidebar navigation
   ═══════════════════════════════════════════ */
const sidebarNav = $("#sidebar-nav");
if (sidebarNav) {
  sidebarNav.addEventListener("click", (e) => {
    const item = e.target.closest("[data-target]");
    if (!item) return;
    const target = document.getElementById(item.dataset.target);
    if (!target) return;
    target.open = true;
    target.scrollIntoView({ behavior: "smooth", block: "start" });
    sidebarNav.querySelectorAll(".nav-item").forEach((n) => n.classList.remove("active"));
    item.classList.add("active");
  });

  const sections = [...sidebarNav.querySelectorAll("[data-target]")].map((btn) => ({
    btn,
    el: document.getElementById(btn.dataset.target),
  })).filter((s) => s.el);

  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      const match = sections.find((s) => s.el === entry.target);
      if (match) {
        sidebarNav.querySelectorAll(".nav-item").forEach((n) => n.classList.remove("active"));
        match.btn.classList.add("active");
      }
    }
  }, { rootMargin: "-20% 0px -60% 0px" });

  sections.forEach((s) => observer.observe(s.el));
}

/* ═══════════════════════════════════════════
   Stop deployment
   ═══════════════════════════════════════════ */
const stopBtn = $("#btn-stop");
if (stopBtn) {
  stopBtn.onclick = async () => {
    if (!currentRunId) return;
    stopBtn.disabled = true;
    const origText = stopBtn.innerHTML;
    stopBtn.textContent = "Stopping…";
    try {
      const res = await fetch(`/api/runs/${currentRunId}/stop`, { method: "POST" });
      const d = await res.json();
      if (d.ok && d.stopped) {
        banner("Deployment stopped.", "err");
      }
    } catch { /* tick() will pick up the finished state */ }
    finally {
      stopBtn.disabled = false;
      stopBtn.innerHTML = origText;
    }
  };
}

/* ═══════════════════════════════════════════
   Operations & configuration
   ═══════════════════════════════════════════ */

const yn = (b) => (b ? "✓" : "✗");

function renderHealth(d) {
  const box = $("#health-box");
  if (!box) return;
  if (!d.configured) {
    box.className = "wide banner err";
    box.innerHTML = "<strong>Not configured.</strong> Enter your credentials below and press " +
      "<strong>Save configuration</strong> — the dashboard writes <code>" + esc(d.env_path) + "</code>.";
    return;
  }
  if (!d.ok) {
    box.className = "wide banner err";
    box.innerHTML = `<strong>Configuration problem:</strong> ${esc(d.message || "unusable")}`;
    return;
  }
  // A key that cannot authenticate against the configured endpoint is loadable,
  // so the banner would otherwise read "ok" right up until the run 401s minutes
  // in. Show it as the failure it is, at the top, with the file to fix.
  const warns = d.warnings || [];
  box.className = warns.length ? "wide banner err" : "wide banner ok";
  box.innerHTML = (warns.length
      ? "<strong>Configuration will fail</strong><ul>" +
        warns.map((w) => `<li>${esc(w)}</li>`).join("") +
        `</ul><p class="note">Fix it in the fields below and save — this page writes ` +
        `<code>${esc(d.env_path)}</code>, the only file the pipeline reads.</p>`
      : "<strong>Status</strong>") + dl([
    ["ASC Key ID", esc(d.asc_key_id)],
    [".p8 key file", `${yn(d.asc_p8_exists)} <code>${esc(d.asc_p8_path)}</code>`],
    // Provider, model and key shown together: they are one decision, and the
    // failures worth catching are all disagreements between them.
    ["LLM (NVIDIA)", `<code>${esc(d.nvidia_base_url || "—")}</code> · model ` +
      `<code>${esc(d.nvidia_model || "(unset)")}</code> · key ` +
      `<code>${esc(d.nvidia_key_fingerprint || "(none)")}</code>`],
    ["Config file", `<code>${esc(d.env_path)}</code>`],
    ["Apple ID", esc(d.apple_id || "— (not set)")],
    ["ASC web session", d.session_fresh
      ? "fresh — ready to create apps"
      : `not usable — ${esc(d.session_reason || "none saved")}. Paste a Cookie header below.`],
  ]);
}

async function loadHealth() {
  try {
    const d = await (await fetch("/api/config")).json();
    renderHealth(d);
    // Pre-fill non-secret fields so the operator sees what's set.
    if (d.ok) {
      const set = (k, v) => { const el = $(`[data-cfg="${k}"]`); if (el && v) el.value = v; };
      set("ASC_KEY_ID", d.asc_key_id);
      set("ASC_P8_PATH", d.asc_p8_path);
      set("APPLE_ID", d.apple_id);
      // Tuning knobs show their effective value, not a blank box, so the
      // operator edits what is actually in force. null = "provider default".
      const t = d.tuning || {};
      $$("[data-cfg]").forEach((el) => {
        const k = el.dataset.cfg;
        if (!(k in t)) return;
        if (el.type === "checkbox") el.checked = !!t[k];
        else el.value = t[k] === null || t[k] === undefined ? "" : String(t[k]);
      });
    }
  } catch {
    const box = $("#health-box");
    if (box) { box.className = "wide banner err"; box.textContent = "Could not reach the server."; }
  }
}

if ($("#health-box")) {
  loadHealth();
  $("#btn-health").onclick = loadHealth;

  $("#btn-save-config").onclick = async () => {
    const values = {};
    $$("[data-cfg]").forEach((el) => {
      if (el.type === "checkbox") values[el.dataset.cfg] = el.checked ? "1" : "0";
      else if (el.value.trim()) values[el.dataset.cfg] = el.value.trim();
    });
    const d = await post("/api/config", { values });
    if (d.ok) {
      banner(`✓ ${esc(d.message || "Configuration saved.")}`, "ok");
      modal(d.warning ? "info" : "ok", "Configuration saved",
        (d.warning ? `<p class="note">Saved, but: ${esc(d.warning)}</p>` : "<p>Saved and validated. Tuning changes apply to the next run you launch; runs already in flight keep the values they started with.</p>") +
        `<p class="note">Written to <code>${esc(d.written)}</code>.</p>`);
      loadHealth();
    } else {
      banner(`Could not save configuration: ${esc(d.message || "")}`, "err");
      modal("err", "Save failed", `<p>${esc(d.message || "unknown error")}</p>`);
    }
  };

  $("#btn-save-session").onclick = async () => {
    const cookie = $("#asc-cookie").value.trim();
    if (!cookie) { banner("Paste a Cookie header first.", "err"); return; }
    const d = await post("/api/session", { cookie });
    if (d.ok) {
      banner(`✓ ${esc(d.message)}`, "ok");
      $("#asc-cookie").value = "";
      loadHealth();
    } else {
      banner(`Could not save session: ${esc(d.message || "")}`, "err");
      modal("err", "Session not saved", `<p>${esc(d.message || "unknown error")}</p>`);
    }
  };

  $("#btn-import-console").onclick = () => {
    let doc;
    try { doc = JSON.parse($("#console-json").value); }
    catch (e) { banner(`Console JSON did not parse: ${e.message}`, "err"); return; }
    post("/api/import-console", { document: doc }).then((d) => {
      if (!d.ok) {
        showErrors(d.errors || [{ field: "", message: "not a valid console export" }]);
        return;
      }
      $("#import-json").value = JSON.stringify(d.input, null, 2);
      const s = loadIntoForm(d.input, "console export");
      const mapped = (d.report || []).filter((r) => r.status === "mapped").length;
      if (s) banner(`✓ Console export imported — ${mapped} field(s) mapped into the form.`, "ok");
    });
  };

  $("#btn-update").onclick = async () => {
    const btn = $("#btn-update");
    btn.disabled = true; const t = btn.textContent; btn.textContent = "Updating…";
    try {
      const d = await post("/api/update", {});
      if (d.ok) modal("ok", "Update", `<p>${esc(d.message)}</p>`);
      else modal("err", "Update failed", `<p>${esc(d.message || "unknown error")}</p>`);
    } finally { btn.disabled = false; btn.textContent = t; }
  };
}

/* ---------- deployment history ---------- */

async function loadHistory() {
  const box = $("#history-list");
  if (!box) return;
  let runs = [];
  try { runs = (await (await fetch("/api/runs")).json()).runs || []; }
  catch { box.innerHTML = `<div class="muted">Could not reach the server.</div>`; return; }
  if (!runs.length) { box.innerHTML = `<div class="muted">No runs yet.</div>`; return; }
  box.innerHTML = `<div class="card-grid">` + runs.map((r) => {
    const title = r.mode === "resume"
      ? `<code>${esc(r.job_id || r.run_id)}</code>`
      : `<code>${esc(r.bundle_id || "?")}</code> <span class="card-ver">v${esc(r.version || "?")}</span>`;
    return `<button type="button" class="card-item" data-run="${esc(r.run_id)}">` +
      `<div class="card-top"><span class="badge badge-${esc(r.mode || "deploy")}">${esc(r.mode || "deploy")}</span>` +
      `<span class="card-time">${esc(r.started_at || "")}</span></div>` +
      `<div class="card-title">${title}</div>` +
      `<div class="card-sub">${esc(r.run_id)}</div></button>`;
  }).join("") + `</div>`;
  box.querySelectorAll(".card-item").forEach((b) =>
    (b.onclick = () => watchRun(b.dataset.run, $("#sec-history"))));
}

if ($("#history-list")) {
  loadHistory();
  const hb = $("#btn-history");
  if (hb) hb.onclick = loadHistory;
}

/* ---------- resume a halted job ---------- */

async function loadJobs() {
  const box = $("#jobs-list");
  if (!box) return;
  let d;
  try { d = await (await fetch("/api/jobs")).json(); }
  catch { box.innerHTML = `<div class="muted">Could not reach the server.</div>`; return; }
  if (!d.ok) { box.innerHTML = `<div class="muted">${esc(d.message || "Could not load jobs.")}</div>`; return; }
  const jobs = d.jobs || [];
  if (!jobs.length) { box.innerHTML = `<div class="muted">No jobs yet.</div>`; return; }
  const badgeClass = { DONE: "ok", HALTED: "warn", FAILED: "err" };
  box.innerHTML = `<div class="card-grid">` + jobs.map((j) => {
    const done = !j.resumable;
    const err = j.last_error
      ? `<div class="card-err">${esc(j.last_error.slice(0, 160))}</div>` : "";
    return `<button type="button" class="card-item" data-job="${esc(j.id)}" ${done ? "disabled" : ""}>` +
      `<div class="card-top"><span class="badge badge-${badgeClass[j.status] || "muted"}">${esc(j.status)}</span>` +
      `<span class="card-time">${esc(j.updated_at)}</span></div>` +
      `<div class="card-title"><code>${esc(j.id)}</code></div>` +
      `<div class="card-sub">phase: ${esc(j.phase)}${j.attempt_count ? ` · attempt ${esc(j.attempt_count)}` : ""}` +
      `${done ? "" : " · click to select"}</div>${err}</button>`;
  }).join("") + `</div>`;
  // Clicking a card only SELECTS the job (fills the id field) — it never launches.
  // The operator can then paste corrected input, and only the Resume Job button
  // starts the run. Launching on card click skipped the corrected-input step.
  box.querySelectorAll(".card-item[data-job]").forEach((b) =>
    (b.onclick = () => {
      $("#resume-job-id").value = b.dataset.job;
      box.querySelectorAll(".card-item").forEach((c) => c.classList.remove("selected"));
      b.classList.add("selected");
      $("#resume-job-id").scrollIntoView({ behavior: "smooth", block: "center" });
    }));
}

async function resumeJob(jobId) {
  const id = (jobId || $("#resume-job-id").value || "").trim();
  if (!id) { banner("Enter a job id to resume, or pick one from the list.", "err"); return; }
  // Optional corrected input: parse it here so bad JSON is caught before the POST.
  const raw = ($("#resume-input")?.value || "").trim();
  let payload = {};
  if (raw) {
    try { payload = { input: JSON.parse(raw) }; }
    catch (e) { banner(`Corrected input is not valid JSON: ${esc(e.message)}`, "err"); return; }
  }
  const btn = $("#btn-resume");
  if (btn) btn.disabled = true;
  try {
    const d = await post(`/api/jobs/${encodeURIComponent(id)}/resume`, payload);
    if (!d.ok) {
      const detail = d.errors ? d.errors.map((e) => `${e.field}: ${e.message}`).join("; ") : d.message;
      banner(`✗ ${esc(detail || "Could not resume.")}`, "err");
      return;
    }
    if (!d.started) { banner(esc(d.message), "ok"); return; }
    banner(`✓ ${esc(d.message)}`, "ok");
    watchRun(d.run_id, $("#sec-resume"));   // resumed here -> panel below it
    loadJobs();
  } finally {
    if (btn) btn.disabled = false;
  }
}

if ($("#jobs-list")) {
  loadJobs();
  const jb = $("#btn-jobs");
  if (jb) jb.onclick = loadJobs;
  const rb = $("#btn-resume");
  if (rb) rb.onclick = () => resumeJob();
}

/* ---------- remembered contact + privacy-policy defaults ----------
   Pre-fill the operator's saved contact info and privacy-policy URL, but only
   into fields that are still empty, so a loaded input.json or anything the user
   already typed always wins. The server re-saves these on every deploy, so the
   latest values entered become the next default. */
async function applyDefaults() {
  let defaults;
  try { defaults = (await (await fetch("/api/defaults")).json()).defaults || {}; }
  catch { return; }
  for (const [df, val] of Object.entries(defaults)) {
    const el = q(df);
    if (el && !el.value) el.value = val;
  }
}
applyDefaults();

const submitReviewBtn = $("#btn-submit-review");
if (submitReviewBtn) {
  submitReviewBtn.onclick = async () => {
    if (!submittableRunId) return;
    submitReviewBtn.disabled = true;
    const t = submitReviewBtn.textContent; submitReviewBtn.textContent = "Submitting…";
    try {
      const d = await post(`/api/runs/${submittableRunId}/submit`, {});
      if (d.ok) {
        submitReviewBtn.classList.add("hidden");
        submittableRunId = null;
        banner(`✓ ${esc(d.message)}`, "ok");
        modal("ok", "Submitted to App Review", dl([
          ["Review submission id", esc(d.submission_id || "—")],
          ["State", esc(d.state || "—")],
        ]) + `<p class="note">Apple's review typically takes a few days to ~2-3 weeks.</p>`);
      } else {
        banner(`Submit failed: ${esc(d.message || "")}`, "err");
        modal("err", "Submit failed", `<p>${esc(d.message || "unknown error")}</p>` +
          `<p class="note">The deployed build is untouched — fix the cause and press Submit again.</p>`);
      }
    } finally {
      submitReviewBtn.disabled = false; submitReviewBtn.textContent = t;
    }
  };
}

/* ═══════════════════════════════════════════
   Mobile sidebar toggle
   ═══════════════════════════════════════════ */
const mobileToggle = $("#mobile-toggle");
const sidebar = $("#sidebar");
if (mobileToggle && sidebar) {
  mobileToggle.onclick = () => sidebar.classList.toggle("open");
  document.addEventListener("click", (e) => {
    if (sidebar.classList.contains("open") &&
        !sidebar.contains(e.target) && e.target !== mobileToggle) {
      sidebar.classList.remove("open");
    }
  });
}

/* ═══════════════════════════════════════════
   Field suggestions (Chrome-style autofill)
   The form submits over fetch, never a real form submit, so the browser never
   records field history of its own. We keep our own: every value typed is saved
   per-field in localStorage and offered back through a native <datalist> — the
   same dropdown the category/locale fields already use. Per-machine convenience
   only; nothing is sent anywhere and losing it costs one retype.
   ═══════════════════════════════════════════ */
const SUGGEST_KEY = "asc-suggest";
const SUGGEST_MAX = 10;

// Only free-text inputs, and never a field with a curated list (categories,
// locales) or a secret. Passwords must never land in localStorage.
function suggestFields() {
  return $$("input[data-field]").filter((el) =>
    !["checkbox", "radio", "password"].includes(el.type) &&
    !el.hasAttribute("list") &&
    !/password/i.test(el.dataset.field));
}

function readSuggest() {
  try { return JSON.parse(localStorage.getItem(SUGGEST_KEY)) || {}; }
  catch { return {}; }
}

function saveSuggestions() {
  const store = readSuggest();
  for (const el of suggestFields()) {
    const val = el.value.trim();
    if (!val) continue;
    const prev = (store[el.dataset.field] || []).filter((v) => v !== val);
    store[el.dataset.field] = [val, ...prev].slice(0, SUGGEST_MAX);  // most-recent first
  }
  try { localStorage.setItem(SUGGEST_KEY, JSON.stringify(store)); } catch { /* private mode */ }
}

function hydrateSuggestions() {
  const store = readSuggest();
  for (const el of suggestFields()) {
    const values = store[el.dataset.field];
    if (!values || !values.length) continue;
    const id = `sug:${el.dataset.field}`;
    let dl = document.getElementById(id);
    if (!dl) { dl = document.createElement("datalist"); dl.id = id; document.body.appendChild(dl); }
    dl.replaceChildren(...values.map((v) => { const o = document.createElement("option"); o.value = v; return o; }));
    el.setAttribute("list", id);
  }
}

// Save on either action — even a failed validate is worth remembering, so the
// value is suggested next time regardless of whether it passed the gate.
$("#btn-validate")?.addEventListener("click", saveSuggestions);
$("#btn-deploy")?.addEventListener("click", saveSuggestions);
hydrateSuggestions();
