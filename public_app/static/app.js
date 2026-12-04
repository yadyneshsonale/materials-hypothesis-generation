"use strict";
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const FIELDS = [["hypothesis", "Hypothesis"], ["material_initial_state", "Starting material"], ["intervention", "Intervention"],
  ["conditions", "Conditions"], ["structural_mediator", "Structural mediator"], ["mechanism", "Mechanism"],
  ["predicted_outcome", "Predicted outcome"], ["baseline", "Baseline"], ["boundary", "Boundary"], ["uncertainty", "Uncertainty"]];
let ME = null, current = null, events = [], papersById = {}, lastJob = null, pollGen = 0;
const detailCache = {};

async function api(path, opts = {}) {
  const res = await fetch(path, {credentials: "same-origin", ...opts});
  if (res.status === 401) { location.href = "/login"; throw new Error("not signed in"); }
  if (!res.ok) {
    let msg = res.statusText;
    try { msg = (await res.json()).detail || msg; } catch (e) { /* not JSON */ }
    throw new Error(msg);
  }
  return res.json();
}
const post = (path, body) => api(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
const fmt = s => s ? `${Math.floor(s / 60)} min ${Math.round(s % 60)} s` : "–";
const when = t => t ? new Date(t * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"}) : "";

// ------------------------------------------------------------------ setup
async function init() {
  ME = await api("/api/me");
  $("who").textContent = ME.name;
  $("until").textContent = ME.until ? `open until ${ME.until}` : "";
  document.querySelectorAll(".m-agents").forEach(e => e.textContent = ME.models.agents);
  document.querySelectorAll(".m-critic").forEach(e => e.textContent = ME.models.critic || ME.models.agents);
  document.querySelectorAll(".m-screen").forEach(e => e.textContent = ME.models.screen);
  const chips = ME.samples.map(s => `<span class="chip" title="${esc(s)}">${esc(s)}</span>`).join("");
  $("samples").innerHTML = chips; $("helpSamples").innerHTML = chips;
  document.querySelectorAll(".chip").forEach(c => c.onclick = () => {
    if (current) newQuestion();
    $("query").value = c.title; $("help").hidden = true; showTab("ask");
  });
  $("n").max = ME.limits.n_papers[1]; $("r").max = ME.limits.max_rounds[1];
  $("n").value = ME.limits.n_papers[2]; $("r").value = ME.limits.max_rounds[2];
  buildRatingForm();
  estimate();
  if (ME.admin) $("tabAll").hidden = false;
  if (ME.readonly) {  // the admin without a user account: viewing only
    $("tabAsk").textContent = "Session"; $("tabSessions").hidden = true;
    document.querySelector("#askView .card h2").textContent = "Research question (asked by the user)";
    $("samples").hidden = true; setFormLocked(true); $("new").hidden = true;
  }
  if (!ME.welcomed) $("help").hidden = false;
  const fromHash = location.hash.length > 1 ? location.hash.slice(1) : null;
  if (fromHash === "all" && ME.admin) showTab("all");
  else if (fromHash) openRun(fromHash);
  else if (ME.readonly) showTab("all");
  else {
    const runs = await api("/api/runs");
    const active = runs.find(r => ["queued", "running"].includes(r.status));
    if (active) openRun(active.id);
  }
}

function showTab(name) {
  $("askView").hidden = name !== "ask"; $("sessionsView").hidden = name !== "sessions"; $("allView").hidden = name !== "all";
  $("tabAsk").classList.toggle("active", name === "ask"); $("tabSessions").classList.toggle("active", name === "sessions");
  $("tabAll").classList.toggle("active", name === "all");
  if (name === "sessions") loadSessions();
  if (name === "all") { history.replaceState(null, "", "#all"); loadAll(); }
}
$("tabAll").onclick = () => showTab("all");
$("tabAsk").onclick = () => showTab("ask");
$("tabSessions").onclick = () => showTab("sessions");
$("helpLink").onclick = e => { e.preventDefault(); $("help").hidden = false; };
$("closeHelp").onclick = () => { $("help").hidden = true; if (!ME.welcomed) { ME.welcomed = true; post("/api/welcome", {}); } };
$("help").onclick = e => { if (e.target === $("help")) $("closeHelp").onclick(); };
document.querySelectorAll("[data-preset]").forEach(b => b.onclick = () => {
  const [n, r] = b.dataset.preset.split(","); $("n").value = n; $("r").value = r; estimate();
});
const estimate = () => {
  const n = +$("n").value || 6, r = +$("r").value || 5;
  $("estimate").textContent = `about ${Math.round(6 + r * 0.8 + n * 0.2)}–${Math.round(10 + r * 2 + n * 0.5)} min`;
};
$("n").oninput = $("r").oninput = estimate;

// ------------------------------------------------------------------ runs
$("go").onclick = async () => {
  const body = {query: $("query").value.trim(), n_papers: +$("n").value, max_rounds: +$("r").value};
  if (body.query.length < 20) { alert("Please write a full research question (at least 20 characters)."); return; }
  $("go").disabled = true;
  try { const {id} = await post("/api/runs", body); openRun(id); }
  catch (e) { alert("Could not start: " + e.message); $("go").disabled = false; }
};
$("new").onclick = () => newQuestion();

function setFormLocked(locked) {
  $("query").readOnly = locked; $("n").disabled = $("r").disabled = locked;
  $("go").hidden = locked; $("go").disabled = false; $("new").hidden = !locked || (ME && ME.readonly);
  document.querySelectorAll("[data-preset]").forEach(b => b.disabled = locked);
}

function newQuestion() {
  current = null; pollGen++; events = []; lastJob = null;
  history.replaceState(null, "", location.pathname);
  $("query").value = ""; setFormLocked(false);
  $("statusCard").hidden = true; $("stepsCard").hidden = true; $("rateCard").hidden = true;
  $("final").innerHTML = '<p class="empty">Ask a question to see the agents\' hypothesis.</p>';
  $("papers").innerHTML = '<p class="empty">No papers yet.</p>'; $("retrieval").innerHTML = "";
  $("events").innerHTML = '<p class="empty">No interactions yet.</p>'; $("convSummary").textContent = "";
  $("chat").innerHTML = '<p class="empty">No messages yet.</p>'; $("synthChat").innerHTML = '<p class="empty">Not run yet.</p>';
  $("stepper").innerHTML = ""; $("ownerCard").hidden = true;
  estimate();
}

function openRun(id) {
  showTab("ask");
  current = id; events = []; lastJob = null; papersById = {}; chatState = {paper: null, n: -1}; synthState = {n: -1};
  $("chat").innerHTML = '<p class="empty">No messages yet.</p>'; $("synthChat").innerHTML = '<p class="empty">Not run yet.</p>';
  $("ownerCard").hidden = true;
  const gen = ++pollGen;
  history.replaceState(null, "", "#" + id);
  setFormLocked(true);
  $("final").innerHTML = '<p class="empty">Loading…</p>';
  $("papers").innerHTML = '<p class="empty">Searching…</p>'; $("events").innerHTML = ""; $("retrieval").innerHTML = "";
  $("statusCard").hidden = false; $("stepsCard").hidden = false; $("rateCard").hidden = true; $("rateMsg").textContent = "";
  delete $("rateCard").dataset.filled;
  poll(gen, true);
}

async function poll(gen, first) {
  let job;
  try { job = await api(`/api/runs/${current}?since=${events.length}&wait=${first ? 0 : 1}`); }
  catch (e) {
    if (gen !== pollGen) return;
    if (/unknown run/.test(e.message)) { newQuestion(); return; }
    setTimeout(() => gen === pollGen && poll(gen, false), 5000); return;
  }
  if (gen !== pollGen) return;
  events.push(...job.events); lastJob = job;
  $("query").value = job.query; $("n").value = job.n_papers; $("r").value = job.max_rounds; estimate();
  if (job.owner && !job.mine) {
    $("ownerCard").hidden = false;
    $("ownerCard").innerHTML = `<b>Viewing ${esc(job.owner.name)}'s session</b> <span class="muted">(${esc(job.owner.email)}) ·
      submitted ${esc(when(job.submitted))} · read-only</span> · <a href="#all" id="backAll">back to all sessions</a>
      ${job.rating ? `<br>Their rating: plausibility ${job.rating.plausibility}, testability ${job.rating.testability},
        usefulness ${job.rating.usefulness}, novelty ${job.rating.novelty}${job.rating.comment ? ` · “${esc(job.rating.comment)}”` : ""}`
        : '<br><span class="muted">Not rated by the user.</span>'}`;
    $("backAll").onclick = e => { e.preventDefault(); pollGen++; showTab("all"); };
  }
  renderStatus(job); renderPapers(job); renderSteps(job); renderEvents(); renderFinal(job);
  if (job.status === "done" && job.mine !== false) showRating(job);
  if (["queued", "running"].includes(job.status)) poll(gen, false);
}

function renderStatus(job) {
  const labels = {queued: job.position ? `queued (${job.position} run${job.position > 1 ? "s" : ""} ahead)` : "starting",
                  running: "running", done: "done", failed: "failed"};
  $("st").textContent = labels[job.status] || job.status;
  $("stage").textContent = job.status === "queued" ? "waiting for a free slot" : (job.stage || "–");
  $("elapsed").textContent = fmt(job.elapsed);
  $("calls").textContent = events.filter(e => e.type === "call").length;
  $("bar").hidden = !["queued", "running"].includes(job.status);
  $("error").textContent = job.error || "";
}

function outcome(pmcid, job) {
  const pp = job.result?.per_paper?.find(p => p.paper === pmcid);
  if (pp) return pp.n_accepted ? `<span class="ok">${pp.n_accepted} accepted in round ${pp.n_rounds}</span>`
                               : `<span class="bad">dropped after ${pp.n_rounds} rounds</span>`;
  const crit = events.filter(e => e.type === "call" && e.role === "critic" && e.paper === pmcid);
  if (!crit.length) return events.some(e => e.paper === pmcid) ? "generating…" : "waiting";
  return crit.some(e => (e.summary || "").includes("✓✓✓")) ? `<span class="ok">accepted in round ${crit.length}</span>`
                                                            : `critique round ${crit.length}…`;
}

function renderPapers(job) {
  const papers = job.result?.papers || job.papers || [];
  const r = job.result?.retrieval || job.retrieval;
  if (r) {
    const grades = Object.entries(r.screen_grades || {}).sort((a, b) => b[1].grade - a[1].grade);
    $("retrieval").innerHTML = `<p>${r.found} papers found by ${r.searches.length} searches · ${r.admitted} open-access
      research articles · ${r.screened} screened · ${r.relevant} relevant (grade ≥ 2) · ${papers.length} read in full</p>
      <details><summary>Search plan and queries</summary><pre>${esc(JSON.stringify(r.plan.groups, null, 1))}</pre>
      <pre>${esc(r.searches.map(s => `${s.hit_count} hits: ${s.query}`).join("\n\n"))}</pre></details>` +
      (grades.length ? `<details><summary>All ${grades.length} screened candidates</summary><table>
        <tr><th>Grade</th><th>Paper</th></tr>${grades.map(([pm, g]) => `<tr><td>${g.grade}/3</td><td>
        <a href="https://europepmc.org/article/PMC/${esc(pm)}" target="_blank" rel="noopener">${esc(g.title)}</a><br>
        <span class="muted">${esc(g.journal)} · ${esc(g.date)} · ${esc(g.why)}</span></td></tr>`).join("")}</table></details>` : "");
  }
  if (!papers.length) {
    $("papers").innerHTML = `<p class="empty">${["queued", "running"].includes(job.status) ? "Searching…" : "No papers."}</p>`;
    return;
  }
  papersById = Object.fromEntries(papers.map((p, i) => [p.pmcid, i + 1]));
  const sel = $("fPaper").value;
  $("fPaper").innerHTML = '<option value="">all</option>' + papers.map((p, i) =>
    `<option value="${esc(p.pmcid)}">P${i + 1} · ${esc(p.title.slice(0, 50))}</option>`).join("");
  $("fPaper").value = sel;
  const csel = $("cPaper").value;
  $("cPaper").innerHTML = papers.map((p, i) => `<option value="${esc(p.pmcid)}">P${i + 1} · ${esc(p.title.slice(0, 60))} — ${
    esc(outcome(p.pmcid, job).replace(/<[^>]+>/g, ""))}</option>`).join("");
  $("cPaper").value = csel && papersById[csel] ? csel : papers[0].pmcid;
  $("papers").innerHTML = `<table><tr><th>#</th><th>Paper</th><th>Relevance</th><th>Outcome</th></tr>` +
    papers.map((p, i) => `<tr><td>P${i + 1}</td><td><a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.title)}</a><br>
      <span class="muted">${esc(p.first_author)} · ${esc(p.journal)} · ${esc(p.date)}</span></td>
      <td>${esc(p.grade)}/3<br><span class="muted">${esc(p.why)}</span></td><td>${outcome(p.pmcid, job)}</td></tr>`).join("") +
    `</table>`;
}

// ------------------------------------------------------------------ intermediate steps & conversation
let chatState = {paper: null, n: -1}, chatBusy = false, chatPending = false;
let synthState = {n: -1}, synthBusy = false;
$("fRole").onchange = $("fPaper").onchange = () => renderEvents();
$("cPaper").onchange = () => { chatState.n = -1; renderChat(); };
$("step-perpaper").addEventListener("toggle", () => $("step-perpaper").open && renderChat());
$("step-synth").addEventListener("toggle", () => $("step-synth").open && renderSynthChat());
$("step-raw").addEventListener("toggle", () => $("step-raw").open && renderEvents());

const CRIT = [["sound", "sound"], ["testable", "testable"], ["beyond_paper", "beyond paper"]];
const short = (t, n = 260) => { t = String(t ?? ""); return t.length > n ? t.slice(0, n) + "…" : t; };

function formatChatMessages(messages, isSynth = false) {
  let round = 0;
  return messages.map(m => {
    if (m.kind === "retrieval") {
      const items = (m.added || []).map(a => `<code>${esc(a.record_id)}</code> (${esc(a.source || "passage")})`).join(" · ");
      return `<div class="note">Retrieved ${m.added.length} extra passage${m.added.length > 1 ? "s" : ""} for round ${esc(m.round + 1)}
        after soundness critique: ${items}</div>`;
    }
    const head = `<span class="muted">${esc(m.model || "")} · ${esc(m.seconds)} s</span>`;
    if (m.kind === "generator") {
      const label = isSynth ? "Cross-paper synthesizer" : "Generator";
      const what = m.role.endsWith("_revise") ? `revised hypotheses for round ${round + 1}` :
        round ? "new hypotheses" : (isSynth ? "cross-paper hypotheses" : "first hypotheses");
      return `<div class="msg gen"><div class="who"><b>${label}</b> · ${what} · ${head}</div>` +
        (m.hypotheses.length ? m.hypotheses.map((h, i) => `<div class="item"><span class="lbl">H${i + 1}</span>${esc(h.hypothesis)}
          ${(h.source_papers || []).length ? `<div class="sub"><b>Combines:</b> ${h.source_papers.map(p => "P" + (papersById[p] ?? p)).join(" + ")}</div>` : ""}
          ${h.intervention ? `<div class="sub"><b>Intervention:</b> ${esc(short(h.intervention))}</div>` : ""}
          ${h.what_is_new ? `<div class="sub"><b>What is new:</b> ${esc(short(h.what_is_new))}</div>` : ""}
          <details><summary>full hypothesis</summary>${hypBlock(h)}</details></div>`).join("")
          : '<div class="muted">(no valid hypotheses in this reply)</div>') + "</div>";
    }
    round += 1;
    const found = ["paper_did", "paper_reported", "paper_proposed"].some(k => (m[k] || []).length);
    const accepted = m.reviews.filter(r => r.accepted).length;
    return `<div class="msg crit"><div class="who"><b>Critic</b> · round ${round} review · ${head}</div>` +
      (found ? `<details style="margin:0 0 4px"><summary>What the critic found in the paper</summary>${
        [["paper_did", "Did"], ["paper_reported", "Reported"], ["paper_proposed", "Proposed as future work"]].map(([k, l]) =>
          (m[k] || []).length ? `<b>${l}:</b><ul>${m[k].map(x => `<li>${esc(x)}</li>`).join("")}</ul>` : "").join("")}</details>` : "") +
      m.reviews.map(r => `<div class="item"><span class="lbl">${esc(r.id || "?")}</span>${CRIT.map(([k, l]) =>
          `<span class="v ${r[k].pass ? "ok" : "bad"}">${r[k].pass ? "✓" : "✗"} ${l}</span>`).join("")}${r.accepted ? '<span class="acc-badge">accepted</span>' : ""}
        ${CRIT.filter(([k]) => !r[k].pass && r[k].reason).map(([k, l]) => `<div class="sub"><b>${l}:</b> ${esc(r[k].reason)}</div>`).join("")}
        ${!r.accepted && r.fix ? `<div class="sub"><b>Fix:</b> ${esc(r.fix)}</div>` : ""}
        ${!r.accepted && r.evidence_quote ? `<details><summary>quoted evidence</summary>${esc(r.evidence_quote)}</details>` : ""}</div>`).join("") +
      "</div>" + (accepted ? `<div class="note ok">${accepted} hypothesis${accepted > 1 ? "es" : ""} accepted in round ${round}</div>` : "");
  });
}

async function renderChat() {
  const paper = $("cPaper").value;
  if (!paper) { $("chat").innerHTML = '<p class="empty">No papers yet.</p>'; return; }
  const n = events.filter(e => e.paper === paper && (e.type === "context" ||
    (e.type === "call" && (e.role.startsWith("generator") || e.role === "critic")))).length;
  if (chatState.paper === paper && chatState.n === n) return;
  if (chatBusy) { chatPending = true; return; }
  chatBusy = true;
  const run = current;
  let data = null;
  try { data = await api(`/api/runs/${run}/chat?paper=${encodeURIComponent(paper)}`); } catch (e) { /* retried later */ }
  chatBusy = false;
  if (!data || run !== current || paper !== $("cPaper").value) {
    if (chatPending || (data && run === current)) { chatPending = false; renderChat(); }
    return;
  }
  chatPending = false;
  const firstView = chatState.paper !== paper;
  chatState = {paper, n};
  const box = $("chat"), atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 40;
  const msgs = formatChatMessages(data.messages, false);
  const pp = lastJob?.result?.per_paper?.find(p => p.paper === paper);
  if (pp && !pp.n_accepted) msgs.push(`<div class="note bad">No hypothesis accepted after ${pp.n_rounds} rounds: this paper was dropped</div>`);
  else if (!pp && ["queued", "running"].includes(lastJob?.status) && !msgs.join("").includes("note ok"))
    msgs.push('<div class="note">…</div>');
  if (!data.messages.length) msgs.push('<p class="empty">The generator has not replied for this paper yet.</p>');
  box.innerHTML = contextBlock(data.context) + msgs.join("");
  if (firstView) box.scrollTop = 0;
  else if (atBottom) box.scrollTop = box.scrollHeight;
}

async function renderSynthChat() {
  const n = events.filter(e => e.type === "call" && ["synthesizer", "synthesizer_revise", "critic_synth"].includes(e.role)).length;
  if (synthState.n === n && n > 0) return;
  if (!n) {
    $("synthChat").innerHTML = `<p class="empty">${lastJob?.status === "done" && !lastJob?.result?.m2_report
      ? "Not part of this earlier run." : "No cross-paper synthesis messages yet."}</p>`;
    return;
  }
  if (synthBusy) return;
  synthBusy = true;
  const run = current;
  let data = null;
  try { data = await api(`/api/runs/${run}/chat?paper=__synth__`); } catch (e) { /* ignore */ }
  synthBusy = false;
  if (!data || run !== current) return;
  synthState = {n};
  const msgs = formatChatMessages(data.messages, true);
  $("synthChat").innerHTML = msgs.join("") || '<p class="empty">No cross-paper hypotheses produced.</p>';
}

function renderSteps(job) {
  const r = job.result, m2 = r?.m2_report, ret = r?.retrieval || job.retrieval;
  const calls = events.filter(e => e.type === "call");
  const stages = events.filter(e => e.type === "stage").map(e => e.stage);
  const hasRole = pfx => calls.some(c => c.role.startsWith(pfx));
  const running = ["queued", "running"].includes(job.status);
  const done = job.status === "done";
  const legacy = done && !m2;
  const lastStage = stages[stages.length - 1] || "";

  const planOk = Boolean(ret?.plan) || hasRole("search_planner");
  const retOk = Boolean((r?.papers || job.papers || []).length);
  const exOk = Boolean(m2?.existing_solutions) || hasRole("existing_solutions");
  const ppCalls = calls.filter(c => c.role.startsWith("generator") || c.role === "critic");
  const ppOk = Boolean(r?.per_paper?.length) || (hasRole("synthesizer") || hasRole("narrow"));
  const synthCalls = calls.filter(c => ["synthesizer", "synthesizer_revise", "critic_synth"].includes(c.role));
  const synthOk = Boolean(m2) || hasRole("narrow");
  const tournOk = Boolean(r?.tournament && Object.keys(r.tournament).length) || hasRole("novelty_query");
  const novOk = Boolean(m2?.novelty_checks?.length) || hasRole("final_enricher");
  const enrOk = Boolean(m2?.scientific_basis);

  const st = (isDone, isActive, isSkip = false) => isSkip ? "skip" : isDone ? "done" : (running && isActive ? "active" : "pending");
  const steps = [
    {id: "plan", num: "1", label: "Search plan", state: st(planOk, lastStage === "plan"),
     meta: ret?.plan ? `${Object.keys(ret.plan.groups || {}).length} groups · ${(ret.plan.searches || []).length} searches` : ""},
    {id: "retrieve", num: "2", label: "Retrieve & screen", state: st(retOk, ["search", "screen", "select"].includes(lastStage)),
     meta: ret ? `${ret.found} found → ${ret.screened} screened → ${(r?.papers || job.papers || []).length} read` : ""},
    {id: "existing", num: "3", label: "Existing solutions", state: st(exOk, lastStage === "existing", legacy),
     meta: m2?.existing_solutions ? `${(m2.existing_solutions.known_solutions || []).length} found` : (legacy ? "n/a" : "")},
    {id: "perpaper", num: "4", label: "Per-paper chat", state: st(ppOk, lastStage === "loops"),
     meta: ppCalls.length ? `${ppCalls.length} calls${r?.summary ? ` · ${r.summary.accepted} accepted` : ""}` : ""},
    {id: "synth", num: "5", label: "Cross-paper", state: st(synthOk, lastStage === "synthesize", legacy),
     meta: legacy ? "n/a" : (r?.summary ? `${r.summary.multi_paper_accepted || 0} accepted` : (synthCalls.length ? `${synthCalls.length} calls` : ""))},
    {id: "tournament", num: "6", label: "Tournament", state: st(tournOk, lastStage === "tournament"),
     meta: r?.matches ? `${r.matches.length} matches` : (calls.filter(c => c.role === "narrow").length ? `${calls.filter(c => c.role === "narrow").length} calls` : "")},
    {id: "novelty", num: "7", label: "Novelty check", state: st(novOk, lastStage === "novelty", legacy),
     meta: m2?.novelty_checks ? `${m2.novelty_checks.length} checked` : (legacy ? "n/a" : "")},
    {id: "enrich", num: "8", label: "Final synthesis", state: st(enrOk, lastStage === "enrich", legacy),
     meta: m2?.papers_cited ? `${m2.papers_cited.length} papers` : (legacy ? "n/a" : "")},
  ];

  // Top clickable stepper pills
  const icon = s => s === "done" ? "✓" : s === "active" ? "●" : s === "skip" ? "–" : "○";
  $("stepper").innerHTML = steps.map(s => `<button type="button" class="pill ${s.state}" data-jump="${s.id}">
    <span>${icon(s.state)}</span><b>${s.num}.</b> ${s.label}${s.meta ? ` <span class="muted">(${esc(s.meta)})</span>` : ""}</button>`).join("");
  $("stepper").querySelectorAll("[data-jump]").forEach(b => b.onclick = () => {
    const el = $(`step-${b.dataset.jump}`);
    if (!el) return;
    el.open = true;
    el.scrollIntoView({behavior: "smooth", block: "start"});
  });

  // Update each accordion card header state & metadata
  steps.forEach(s => {
    const card = $(`step-${s.id}`);
    if (!card) return;
    card.classList.remove("done", "active", "skip");
    if (s.state !== "pending") card.classList.add(s.state);
    card.querySelector(".step-meta").textContent = s.meta || (s.state === "active" ? "running…" : "");
  });
  const rawMeta = $("step-raw")?.querySelector(".step-meta");
  if (rawMeta) rawMeta.textContent = `${calls.length} calls`;

  // Body 1: Search plan
  if (ret?.plan) {
    const groups = Object.entries(ret.plan.groups || {});
    $("body-plan").innerHTML = `<div class="group-grid">${groups.map(([k, v]) => `<div class="group-box"><b>${esc(k)}</b>
      ${(v || []).map(p => `<span class="tag">${esc(p)}</span>`).join("")}</div>`).join("")}</div>
      <div class="small"><b>Planned searches (${(ret.plan.searches || []).length}):</b>
      ${(ret.plan.searches || []).map(s => `<span class="tag">${esc(s.join(" AND "))}</span>`).join("")}</div>`;
  } else {
    const pc = calls.find(c => c.role.startsWith("search_planner"));
    $("body-plan").innerHTML = pc ? `<p class="muted">${esc(pc.summary)} (${esc(pc.seconds)} s)</p>`
                                  : '<p class="empty">Waiting for search planner…</p>';
  }

  // Body 3: Existing solutions
  if (m2?.existing_solutions) {
    const ex = m2.existing_solutions;
    $("body-existing").innerHTML = `<p><span class="tag ${ex.already_solved ? "ok" : ""}">${ex.already_solved
      ? "Already solved in retrieved papers" : "Open / partial solutions"}</span></p>
      ${ex.summary ? `<p>${esc(ex.summary)}</p>` : ""}
      ${(ex.known_solutions || []).length ? `<ul>${ex.known_solutions.map(k => `<li><b>${esc(k.paper || k.pmcid || "Paper")}:</b>
        ${esc(k.solution)} — <i>Outcome:</i> ${esc(k.outcome)}${k.limitations ? ` <span class="muted">(${esc(k.limitations)})</span>` : ""}</li>`).join("")}</ul>`
        : '<p class="muted">No direct existing solutions listed.</p>'}`;
  } else {
    $("body-existing").innerHTML = `<p class="empty">${legacy ? "Not part of this earlier run." : "Waiting…"}</p>`;
  }

  // Body 6: Tournament
  if (r?.ranked?.length) {
    const byLbl = Object.fromEntries(r.ranked.map(h => [h.label, h]));
    const standings = `<table><tr><th>Rank</th><th>ID</th><th>Origin</th><th>Score</th><th>Hypothesis</th></tr>` +
      r.ranked.map((h, i) => `<tr><td>#${i + 1}</td><td><b>${esc(h.label)}</b></td>
        <td>${h.origin === "multi_paper" ? '<span class="tag ok">cross-paper</span>' : `P${papersById[h.paper] ?? "?"}`}</td>
        <td class="small">${esc(points(r, h, i))}</td><td>${esc(short(h.fields.hypothesis, 180))}</td></tr>`).join("") + `</table>`;
    const matches = (r.matches || []).length ? `<h4 style="margin:12px 0 6px;font-size:13.5px">Match-by-match results (${r.matches.length})</h4>` +
      r.matches.map((m, i) => {
        const resTxt = m.result === 1 ? `${esc(m.a)} won both orders` : m.result === 0 ? `${esc(m.b)} won both orders` : "Split / tie (0.5 each)";
        return `<div class="match-card"><div class="small"><b>Match ${i + 1}:</b> ${esc(m.a)} vs ${esc(m.b)} · <span class="tag">${resTxt}</span></div>
          ${(m.reasons || []).map((rs, k) => `<div class="small muted" style="margin-top:3px"><b>Order ${k + 1} (${rs.a_first ? `${esc(m.a)} first` : `${esc(m.b)} first`}) → picked ${esc(rs.winner)}:</b> ${esc(rs.reason)}</div>`).join("")}</div>`;
      }).join("") : '<p class="muted small">Single candidate — no pairwise matches needed.</p>';
    $("body-tournament").innerHTML = standings + matches;
  } else {
    const nc = calls.filter(c => c.role === "narrow");
    $("body-tournament").innerHTML = nc.length ? `<ul>${nc.map(c => `<li class="small">${esc(c.summary)} (${esc(c.seconds)} s)</li>`).join("")}</ul>`
                                               : '<p class="empty">Waiting for tournament…</p>';
  }

  // Body 7: Novelty verification (all top-3 checked candidates)
  if (m2?.novelty_checks?.length) {
    $("body-novelty").innerHTML = m2.novelty_checks.map(nv => {
      const cls = nv.status === "novel" ? "ok" : nv.status === "already_reported" ? "bad" : "";
      return `<div class="nv-card ${cls}"><div><b>Candidate ${esc(nv.label || "?")}</b> <span class="tag ${cls}">${esc(nv.status)}</span>
        <span class="muted small">· ${nv.papers_checked || 0} papers checked</span></div>
        <p class="small">${esc(nv.summary || "")}</p>
        <div class="muted small">Queries: ${esc((nv.queries || []).join(" | "))}</div>
        ${(nv.closest_prior_work || []).length ? `<details style="margin-top:4px"><summary class="small">Closest prior work (${nv.closest_prior_work.length})</summary>
          <ul class="small">${nv.closest_prior_work.map(w => `<li><b>${esc(w.title)}</b> (${esc(w.year || "")}, <code>${esc(w.id || "")}</code>) — ${esc(w.relation)}</li>`).join("")}</ul></details>` : ""}</div>`;
    }).join("");
  } else {
    const nvc = calls.filter(c => c.role.startsWith("novelty_"));
    $("body-novelty").innerHTML = nvc.length ? `<ul>${nvc.map(c => `<li class="small"><b>${esc(c.role)}:</b> ${esc(c.summary)}</li>`).join("")}</ul>`
                                             : `<p class="empty">${legacy ? "Not part of this earlier run." : "Waiting…"}</p>`;
  }

  // Body 8: Final synthesis
  if (m2?.scientific_basis) {
    const fc = calls.find(c => c.role === "final_enricher");
    $("body-enrich").innerHTML = `<p>Synthesized across <b>${(m2.papers_cited || []).length} papers</b> (${esc((m2.papers_cited || []).join(", "))})
      ${fc ? `using ${esc(fc.model)} in ${esc(fc.seconds)} s` : ""}. Built Sections 2–5 (multi-paper scientific basis, experimental approach,
      validity protocol &amp; pitfalls, and literature-anchored uncertainty). <a href="#final">Jump to final hypothesis ↑</a></p>`;
  } else {
    $("body-enrich").innerHTML = `<p class="empty">${legacy ? "Not part of this earlier run." : "Waiting…"}</p>`;
  }

  // Refresh open chats live
  if ($("step-perpaper").open) renderChat();
  if ($("step-synth").open) renderSynthChat();
}

function renderEvents() {
  const calls = events.filter(e => e.type === "call");
  const byRole = {};
  calls.forEach(e => { const k = e.role.replace(/_retry$/, ""); byRole[k] = (byRole[k] || 0) + 1; });
  $("convSummary").textContent = calls.length ? `${calls.length} model calls: ` +
    Object.entries(byRole).map(([k, v]) => `${v} ${k}`).join(", ") : "";
  if (!$("step-raw").open) return;
  const role = $("fRole").value, paper = $("fPaper").value;
  const shown = events.filter(e => e.type === "stage" ? (!role && !paper)
    : e.type === "call" && (!role || e.role.startsWith(role)) && (!paper || e.paper === paper));
  const box = $("events");
  if (!shown.length) { box.innerHTML = '<p class="empty">No interactions yet.</p>'; return; }
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  const open = new Set([...box.querySelectorAll("details[open][data-seq]")].map(d => d.dataset.seq));
  box.innerHTML = shown.map(e => e.type === "stage"
    ? `<div class="ev stage">▸ ${esc(e.text)} <span class="muted">(${fmt(e.t)})</span></div>`
    : `<div class="ev"><details data-seq="${e.seq}" ${open.has(String(e.seq)) ? "open" : ""}><summary>
      <span class="role">${esc(e.role)}</span>${e.paper ? `<span class="tag">P${papersById[e.paper] ?? "?"}</span>` : ""}
      <span class="tag">${esc(e.model)}</span><span class="muted">${esc(e.seconds)}s</span> ${esc(e.summary)}</summary>
      <div class="detail" data-seq="${e.seq}"><p class="muted">Loading…</p></div></details></div>`).join("");
  box.querySelectorAll("details[data-seq]").forEach(d => {
    d.addEventListener("toggle", () => d.open && loadDetail(d.dataset.seq));
    if (d.open) loadDetail(d.dataset.seq);
  });
  if (atBottom) box.scrollTop = box.scrollHeight;
}

async function loadDetail(seq) {
  const key = `${current}/${seq}`;
  if (!detailCache[key]) {
    try { detailCache[key] = await api(`/api/runs/${current}/events/${seq}`); }
    catch (e) { return; }
  }
  const e = detailCache[key], el = document.querySelector(`.detail[data-seq="${seq}"]`);
  if (!el) return;
  el.innerHTML = `<div class="muted">Input</div><pre>${esc(JSON.stringify(e.input, null, 1))}</pre>
    <div class="muted">Output</div><pre>${esc(JSON.stringify(e.output, null, 1))}</pre>
    <details><summary class="muted">System prompt</summary><pre>${esc(e.system)}</pre></details>`;
}

// ------------------------------------------------------------------ result and rating
function hypBlock(h, compact = false) {
  const f = h.fields || h, fe = f.falsification_experiment || {};
  const fields = compact ? FIELDS.filter(([k]) => !["predicted_outcome", "uncertainty"].includes(k)) : FIELDS;
  return `<dl class="hyp">${fields.filter(([k]) => f[k]).map(([k, l]) => `<dt>${l}</dt><dd>${esc(f[k])}</dd>`).join("")}
    ${!compact && fe.design ? `<dt>Falsification test</dt><dd>${esc(fe.design)}<br><b>Measurements:</b> ${esc((fe.measurements || []).join("; "))}
      <br><b>Falsified if:</b> ${esc(fe.falsification_rule)}</dd>` : ""}
    ${h.builds_on ? `<dt>Builds on</dt><dd>${esc(h.builds_on)}</dd>` : ""}
    ${h.what_is_new ? `<dt>What is new</dt><dd>${esc(h.what_is_new)}</dd>` : ""}</dl>`;
}

function renderM2Report(r, top, src) {
  const m2 = r.m2_report, ex = m2.existing_solutions || {}, nv = m2.novelty || {};
  const ea = m2.experimental_approach || {}, vp = m2.validity_protocol || {}, qu = m2.quantified_uncertainty || {};
  const f = top.fields || r.final || {};
  const originTag = m2.winner_origin === "multi_paper"
    ? `<span class="tag ok">Cross-paper synthesis (${(m2.winner_source_papers || []).map(p => "P" + (papersById[p] ?? "?")).join(" + ")})</span>`
    : `<span class="tag">Seeded from ${src(top.paper)}</span>`;
  const nvClass = nv.status === "novel" ? "ok" : nv.status === "already_reported" ? "bad" : "";
  const nvLabel = {novel: "Novel (not found in checked literature)", partially_reported: "Partially reported (related precedent exists)",
                   already_reported: "Warning: already reported in literature"}[nv.status] || nv.status || "Checked";
  const s = r.summary || {};
  const totalRounds = (s.rounds || []).reduce((a, b) => a + b, 0);
  const processLine = `<div class="m2-process"><b>How this was generated (iterative):</b> ${s.papers || 0} papers read →
    ${totalRounds} generate–critique–revise rounds (${esc(r.models?.critic || "non-GPT")} critic) →
    ${s.accepted || 0} single-paper + ${s.multi_paper_accepted || 0} cross-paper accepted →
    pairwise tournament (${(r.matches || []).length} matches) → Europe PMC &amp; OpenAlex novelty check →
    multi-paper synthesis.</div>`;

  const sec0 = `<div class="m2-sec"><h3>0. Existing solutions in the retrieved literature
      <span class="tag ${ex.already_solved ? "ok" : ""}">${ex.already_solved ? "Already solved in retrieved papers" : "Open / partial solutions"}</span></h3>
      ${ex.summary ? `<p>${esc(ex.summary)}</p>` : ""}
      ${(ex.known_solutions || []).length ? `<ul>${ex.known_solutions.map(k => `<li><b>${esc(k.paper || k.pmcid || "Paper")}:</b>
        ${esc(k.solution)} — <i>Outcome:</i> ${esc(k.outcome)}${k.limitations ? ` <span class="muted">(Limitations: ${esc(k.limitations)})</span>` : ""}</li>`).join("")}</ul>`
        : '<p class="muted">No direct existing solution was reported in the retrieved papers.</p>'}
      ${(m2.demoted_as_existing || []).length ? `<p class="muted small">Note: ${m2.demoted_as_existing.length} higher-ranked candidate(s)
        were moved here because the novelty check found them already reported.</p>` : ""}</div>`;

  const coreFields = [["hypothesis", "Proposal"], ["material_initial_state", "Starting material"], ["intervention", "Intervention"],
    ["conditions", "Conditions"], ["structural_mediator", "Structural mediator"], ["baseline", "Baseline"], ["boundary", "Boundary"]];
  const sec1 = `<div class="m2-sec rank"><h3>1. Proposed solution (rank 1) ${originTag}
      <span class="muted" style="font-weight:normal">· accepted in round ${esc(top.round)} · ${esc(points(r, top, 0))}</span></h3>
      <dl class="hyp">${coreFields.filter(([k]) => f[k]).map(([k, l]) => `<dt>${l}</dt><dd>${esc(f[k])}</dd>`).join("")}
      ${m2.concrete_prediction ? `<dt>Expected outcome</dt><dd>${esc(m2.concrete_prediction)}</dd>` : ""}</dl></div>`;

  const sec2 = `<div class="m2-sec"><h3>2. Multi-paper scientific basis
      ${(m2.papers_cited || []).length ? `<span class="tag">${m2.papers_cited.length} papers synthesized (${esc(m2.papers_cited.join(", "))})</span>` : ""}</h3>
      <p style="white-space:pre-line">${esc(m2.scientific_basis || f.mechanism || "")}</p>
      ${(r.cited_evidence || []).length ? `<details><summary>Cited evidence passages (${r.cited_evidence.length})</summary>
        ${r.cited_evidence.map(c => `<p><b>${esc(c.source || c.record_id)}</b> <span class="muted">${esc(c.record_id)}</span><br>${esc(c.text)}</p>`).join("")}</details>` : ""}</div>`;

  const sec3 = `<div class="m2-sec"><h3>3. Experimental approach <span class="muted small" style="font-weight:normal">(for the final hypothesis)</span></h3>
      ${ea.overview ? `<p>${esc(ea.overview)}</p>` : ""}
      ${(ea.steps || []).length ? `<ol>${ea.steps.map(st => `<li><b>${esc(st.step)}:</b> ${esc(st.details)}
        ${(st.measurements || []).length ? `<br><span class="muted small">Measurements: ${esc(st.measurements.join("; "))}</span>` : ""}</li>`).join("")}</ol>` : ""}</div>`;

  const sec4 = `<div class="m2-sec"><h3>4. Validity protocol &amp; common pitfalls to avoid</h3>
      ${(vp.strict_rules || []).length ? `<b>Strict validity rules:</b><ul>${vp.strict_rules.map(x => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}
      ${(vp.common_pitfalls || []).length ? `<b>Common flaws &amp; how to avoid them:</b><ul>${vp.common_pitfalls.map(p =>
        `<li><b>${esc(p.pitfall)}:</b> ${esc(p.how_to_avoid)}</li>`).join("")}</ul>` : ""}</div>`;

  const sec5 = `<div class="m2-sec"><h3>5. Expected uncertainty <span class="muted small" style="font-weight:normal">(literature-anchored)</span></h3>
      ${(qu.anchored_estimates || []).length ? `<table><tr><th>Quantity</th><th>Expected range</th><th>Literature basis</th></tr>
        ${qu.anchored_estimates.map(e => `<tr><td>${esc(e.quantity)}</td><td>${esc(e.expected_range)}</td><td>${esc(e.basis)}</td></tr>`).join("")}</table>` : ""}
      ${(qu.unquantifiable_unknowns || []).length ? `<p style="margin-top:8px"><b>Unquantifiable without pilot data:</b></p>
        <ul>${qu.unquantifiable_unknowns.map(u => `<li>${esc(u)}</li>`).join("")}</ul>` : ""}</div>`;

  const sec6 = `<div class="m2-sec"><h3>6. Novelty verification <span class="tag ${nvClass}">${esc(nvLabel)}</span></h3>
      ${nv.summary ? `<p>${esc(nv.summary)}</p>` : ""}
      <p class="muted small">Checked ${nv.papers_checked || 0} papers · Queries: ${esc((nv.queries || []).join(" | "))}. ${esc(nv.scope_note || "")}</p>
      ${(nv.closest_prior_work || []).length ? `<details><summary>Closest prior work (${nv.closest_prior_work.length})</summary>
        <ul>${nv.closest_prior_work.map(w => `<li><b>${esc(w.title)}</b> (${esc(w.year || "")}, <code>${esc(w.id || "")}</code>) — ${esc(w.relation)}</li>`).join("")}</ul></details>` : ""}</div>`;

  return processLine + sec0 + sec1 + sec2 + sec3 + sec4 + sec5 + sec6;
}

function points(r, h, i) {
  const t = r.tournament || {}, n = r.ranked.length, c = parseInt(String(h.label).slice(1)) - 1;
  if (t.format === "single") return "the only accepted hypothesis";
  if (t.format === "round_robin") return `tournament: won ${t.points[i]} of ${n - 1} matches`;
  if (t.format === "swiss+round_robin") return (i < (t.final_points || []).length
    ? `final round: ${t.final_points[i]} of ${t.final_points.length - 1} · ` : "") + `Swiss rounds: ${t.swiss_points[c]} of 5`;
  return "";
}

const verdict = rv => ["sound", "testable", "beyond_paper"].map(k =>
  `<span class="${rv[k]?.pass ? "ok" : "bad"}">${rv[k]?.pass ? "✓" : "✗"} ${k.replace("_", " ")}</span>`).join(" · ");

function renderFinal(job) {
  if (job.status === "failed") { $("final").innerHTML = `<p class="bad">${esc(job.error)}</p>`; return; }
  if (job.status !== "done") {
    $("final").innerHTML = `<p class="empty">${job.status === "queued" ? "Your run is waiting for a free slot." :
      "The agents are working. The retrieved papers and the agent conversation update live; you can leave and come back via My sessions."}</p>`;
    return;
  }
  const r = job.result, s = r.summary || {};
  const src = pm => `P${papersById[pm] ?? "?"}: ${esc((r.papers.find(p => p.pmcid === pm) || {}).title || pm)}`;
  const tokens = r.tokens ? ` · ${Math.round((r.tokens.prompt + r.tokens.completion) / 1000)}k tokens` : "";
  const inTournament = new Set(r.ranked.map(h => h.fields.hypothesis));
  const drafts = (r.per_paper || []).flatMap(p => (p.drafts || []).map(d => ({...d, paper: p.paper})));
  const merged = drafts.filter(d => d.accepted && !inTournament.has(d.fields.hypothesis));
  const rejected = drafts.filter(d => !d.accepted);
  const others = r.ranked.slice(1);
  const top = r.ranked[0];
  const isM2 = Boolean(r.m2_report);
  const mainHtml = isM2 ? renderM2Report(r, top, src) : `<div class="rank"><h3>Final hypothesis (rank 1)
      <span class="muted" style="font-weight:normal">· from ${src(top.paper)} ·
      accepted in round ${esc(top.round)} · ${esc(points(r, top, 0))}</span></h3>${hypBlock(top)}</div>` +
    ((r.cited_evidence || []).length ? `<details><summary>Evidence cited by the final hypothesis (${r.cited_evidence.length})</summary>
      ${r.cited_evidence.map(c => `<p><b>${esc(c.source || c.record_id)}</b> <span class="muted">${esc(c.record_id)}</span><br>
      ${esc(c.text)}</p>`).join("")}</details>` : "");
  $("final").innerHTML = `<p class="muted">${esc(r.models?.agents || r.agent_model || "")}${r.models?.critic ? " · critic: " + esc(r.models.critic) : ""} ·
      ${r.calls} model calls${tokens} · ${r.minutes} min · ${s.accepted} accepted hypotheses from ${s.papers_with_accepted} of ${s.papers} papers → tournament
      (${(r.matches || []).length} matches)${r.tournament?.rank1_tied ? " · rank 1 tied with rank 2" : ""}</p>` +
    mainHtml +
    `<h3 style="font-size:15px;margin:16px 0 6px">Other accepted hypotheses (${others.length + merged.length})
       ${others.length + merged.length ? '<button class="small" id="expandAcc">expand all</button>' : ""}</h3>` +
    (others.length + merged.length ? others.map((h, i) => `<div class="rank"><details class="acc"><summary><b>Rank ${i + 2}</b>
        ${h.origin === "multi_paper" ? '<span class="tag ok">cross-paper</span>' : ""} ·
        ${esc(h.fields.hypothesis)} <span class="muted">· ${src(h.paper)} · accepted in round ${esc(h.round)} ·
        ${esc(points(r, h, i + 1))}</span></summary>${hypBlock(h, isM2)}</details></div>`).join("") +
      merged.map(d => `<div class="rank" style="border-left-color:#999"><details class="acc"><summary><b>Not in the tournament</b>
        (a near-duplicate of a hypothesis above) · ${esc(d.fields.hypothesis)} <span class="muted">· ${src(d.paper)} ·
        accepted in round ${esc(d.round)}</span></summary>${hypBlock(d, isM2)}</details></div>`).join("")
      : `<p class="muted">The critic accepted no other hypothesis: ${s.papers - s.papers_with_accepted} of ${s.papers} papers
         were dropped after their round limit.</p>`) +
    (rejected.length ? `<label class="toggle" style="margin-top:12px"><input type="checkbox" id="showRejected">
        Also show the ${rejected.length} hypotheses the critic rejected in each paper's last round, with its reasons</label>
      <div id="rejectedBox" hidden>${rejected.map(d => `<div class="rank" style="border-left-color:var(--bad)"><details class="acc">
        <summary>${esc(d.fields.hypothesis)} <span class="muted">· ${src(d.paper)} · round ${esc(d.round)}</span><br>
        <span class="small">${verdict(d.review)}</span></summary>${hypBlock(d)}
        <dl class="hyp"><dt>Critic</dt><dd>${["sound", "testable", "beyond_paper"].filter(k => d.review[k] && !d.review[k].pass)
          .map(k => `<b>${k.replace("_", " ")}:</b> ${esc(d.review[k].reason)}`).join("<br>")}
          ${d.review.fix ? `<br><b>Suggested fix:</b> ${esc(d.review.fix)}` : ""}</dd></dl></details></div>`).join("")}</div>` : "");
  if ($("expandAcc")) $("expandAcc").onclick = () => {
    const open = $("expandAcc").textContent === "expand all";
    document.querySelectorAll("#final details.acc").forEach(d => d.open = open);
    $("expandAcc").textContent = open ? "collapse all" : "expand all";
  };
  if ($("showRejected")) $("showRejected").onchange = () => $("rejectedBox").hidden = !$("showRejected").checked;
}

function buildRatingForm() {
  $("rateForm").innerHTML = Object.entries(ME.rating).map(([key, [question, anchors]]) =>
    `<div class="crit"><b>${key[0].toUpperCase() + key.slice(1)}</b><span class="muted small">${esc(question)}</span></div>
     <div class="scale">${anchors.map((a, i) => `<label><input type="radio" name="${key}" value="${i + 1}">
       <span><b>${i + 1}</b> ${esc(a)}</span></label>`).join("")}</div>`).join("");
}

function showRating(job) {
  $("rateCard").hidden = false;
  if ($("rateCard").dataset.filled === current) return;
  $("rateCard").dataset.filled = current;
  document.querySelectorAll("#rateForm input").forEach(i => i.checked = false);
  $("comment").value = "";
  $("rateMsg").textContent = "";
  if (job.rating) {
    Object.keys(ME.rating).forEach(k => {
      const input = document.querySelector(`input[name="${k}"][value="${job.rating[k]}"]`);
      if (input) input.checked = true;
    });
    $("comment").value = job.rating.comment || "";
    $("rateMsg").textContent = `Your rating was saved on ${when(job.rating.ts)}; you can change it.`;
  }
}

$("saveRating").onclick = async () => {
  const body = {comment: $("comment").value};
  for (const k of Object.keys(ME.rating)) {
    const v = document.querySelector(`input[name="${k}"]:checked`);
    if (!v) { $("rateMsg").textContent = `Please choose a score for ${k}.`; return; }
    body[k] = +v.value;
  }
  try { await post(`/api/runs/${current}/rating`, body); $("rateMsg").textContent = "Thank you, your rating is saved."; }
  catch (e) { $("rateMsg").textContent = "Could not save: " + e.message; }
};

// ------------------------------------------------------------------ sessions
async function loadSessions() {
  const runs = await api("/api/runs");
  $("sessions").innerHTML = runs.length ? `<table><tr><th>Submitted</th><th>Question</th><th>Status</th>
      <th>Final hypothesis</th><th>Rated</th><th></th></tr>` + runs.map(r => `<tr><td>${esc(when(r.submitted))}</td>
      <td>${esc(r.query)}<br><span class="muted small">${r.n_papers} papers, ≤ ${r.max_rounds} rounds</span></td>
      <td>${esc(r.status)}${r.minutes ? `<br><span class="muted small">${r.minutes} min</span>` : ""}</td>
      <td>${esc(r.final)}</td><td>${r.rated ? "✓" : r.status === "done" ? '<span class="muted">not yet</span>' : ""}</td>
      <td><button class="small" data-open="${esc(r.id)}">Open</button></td></tr>`).join("") + "</table>"
    : '<p class="empty">No sessions yet. Ask a question to start.</p>';
  document.querySelectorAll("[data-open]").forEach(b => b.onclick = () => openRun(b.dataset.open));
}

function contextBlock(ctx) {
  if (!ctx) return "";
  const passages = ctx.paper_passages || [], bg = ctx.background || [];
  const kg = bg.filter(b => /MatKG/i.test(b.source || "")), texts = bg.filter(b => !/MatKG/i.test(b.source || ""));
  const chars = passages.reduce((a, p) => a + String(p.text || "").length, 0);
  const item = b => `<div class="pass"><span class="muted small">${esc(b.source || "")}${b.section ? " · " + esc(b.section) : ""}
    · <code>${esc(b.record_id)}</code></span><div>${esc(b.text)}</div></div>`;
  return `<div class="ctx"><div class="who"><b>Retrieved context</b> · what the generator and the critic both read for this paper
      (the critic never sees the question)</div>
    <details><summary><b>Paper</b>: ${passages.length} passages of the full text · ${Math.round(chars / 1000)}k characters</summary>
      ${passages.map(item).join("") || '<p class="muted">The full text is not available.</p>'}</details>
    <details><summary><b>Background</b>: ${texts.length} teaching-text passages (DoITPoMS, MIT OCW, LibreTexts, Wikipedia)</summary>
      ${texts.map(item).join("") || '<p class="muted">None.</p>'}</details>
    <details><summary><b>Knowledge graph</b>: ${kg.length} MatKG co-occurrence facts</summary>${kg.map(item).join("") ||
      '<p class="muted">None.</p>'}</details>
    ${ctx.source === "stored" ? '<p class="muted small">This run is from before the context was recorded in full: the background ' +
      'items are those stored with the result, and the paper passages are rebuilt from the cached full text.</p>' : ""}
    ${ctx.source === "recomputed" ? '<p class="muted small">This run failed before its context was recorded: it was recomputed with ' +
      'the same functions and inputs, so it may differ slightly from what the agents saw.</p>' : ""}</div>`;
}

let ALL = [];
async function loadAll() {
  ALL = await api("/api/runs?all=1");
  renderAll();
}
$("allFilter").oninput = () => renderAll();
function renderAll() {
  const q = $("allFilter").value.trim().toLowerCase();
  const rows = ALL.filter(r => !q || `${r.name} ${r.email} ${r.query}`.toLowerCase().includes(q));
  const users = new Set(ALL.map(r => r.email)).size;
  $("allCount").textContent = `${rows.length} of ${ALL.length} sessions · ${users} users · ` +
    `${ALL.reduce((a, r) => a + (r.accepted || 0), 0)} accepted hypotheses`;
  $("allSessions").innerHTML = rows.length ? `<table><tr><th>Submitted</th><th>User</th><th>Question</th><th>Status</th>
      <th>Accepted</th><th>Final hypothesis</th><th>Rated</th><th></th></tr>` + rows.map(r => `<tr><td>${esc(when(r.submitted))}</td>
      <td>${esc(r.name)}<br><span class="muted small">${esc(r.email)}</span></td>
      <td>${esc(r.query)}<br><span class="muted small">${r.n_papers} papers, ≤ ${r.max_rounds} rounds</span></td>
      <td>${esc(r.status)}${r.minutes ? `<br><span class="muted small">${r.minutes} min</span>` : ""}${r.error ?
        `<br><span class="bad small">${esc(short(r.error, 120))}</span>` : ""}</td>
      <td>${r.accepted ?? ""}</td><td>${esc(r.final)}</td><td>${r.rated ? "✓" : ""}</td>
      <td><button class="small" data-open="${esc(r.id)}">Open</button></td></tr>`).join("") + "</table>"
    : '<p class="empty">No sessions.</p>';
  $("allSessions").querySelectorAll("[data-open]").forEach(b => b.onclick = () => openRun(b.dataset.open));
}

init().catch(e => console.error(e));
