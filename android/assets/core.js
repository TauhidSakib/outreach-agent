/* Outreach app core: GitHub data access, tracker editing, and the Claude chat agent.
   No UI here, so tests/test_core.mjs can run all of it under Node. Works in the Android WebView and in Node 18+. */
(function (G) {
  const Core = {};

  /* ---------- encoding ---------- */
  Core.b64d = s => new TextDecoder().decode(Uint8Array.from(atob(String(s).replace(/\n/g, '')), c => c.charCodeAt(0)));
  Core.b64e = s => { const b = new TextEncoder().encode(s); let x = ''; for (let i = 0; i < b.length; i += 0x8000) x += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000)); return btoa(x); };
  Core.sortKeys = o => Array.isArray(o) ? o.map(Core.sortKeys) : (o && typeof o === 'object') ? Object.fromEntries(Object.keys(o).sort().map(k => [k, Core.sortKeys(o[k])])) : o;

  /* ---------- CSV, byte-compatible with Python's csv module (QUOTE_MINIMAL, \r\n) ---------- */
  Core.parseCSV = function (t) {
    const out = []; let row = [], f = '', q = false, started = false;
    for (let i = 0; i < t.length; i++) {
      const c = t[i];
      if (q) { if (c === '"') { if (t[i + 1] === '"') { f += '"'; i++; } else q = false; } else f += c; continue; }
      if (c === '"') { q = true; started = true; }
      else if (c === ',') { row.push(f); f = ''; started = true; }
      else if (c === '\n') { row.push(f); out.push(row); row = []; f = ''; started = false; }
      else if (c !== '\r') { f += c; started = true; }
    }
    if (started || f !== '' || row.length) { row.push(f); out.push(row); }
    const cols = out.shift() || [];
    return { cols, rows: out.map(r => Object.fromEntries(cols.map((c, i) => [c, r[i] ?? '']))) };
  };
  const q1 = v => { v = String(v ?? ''); return /[",\r\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; };
  Core.toCSV = (cols, rows) => [cols.map(q1).join(','), ...rows.map(r => cols.map(c => q1(r[c])).join(','))].join('\r\n') + '\r\n';

  /* ---------- small helpers shared with the Python engine ---------- */
  Core.mkid = (name, uni) => name.toLowerCase().replace(/[^a-z]/g, '').slice(0, 20) + '_' + uni.toLowerCase().replace(/[^a-z]/g, '').slice(0, 10);
  Core.stamp = (d = new Date()) => { const p = d.toLocaleString('sv-SE', { timeZone: 'Asia/Dhaka' }); return p.slice(0, 16); };
  Core.BANNED = /(hope this (e-?mail|message) finds|writing to express|esteemed|renowned|passionat|delve|cutting-edge|groundbreaking|fascinat|align(s|ed)? perfectly|leverag|furthermore|moreover|—|!|\bc?gpa\b|\[|\]|deeply (impressed|inspired)|truly|research assistant)/i;
  Core.checkDraft = function (body, subject, research, last) {
    const bad = [], n = body.trim().split(/\s+/).length;
    if (n < 80 || n > 155) bad.push(`length ${n} words (aim for 90-140)`);
    const first = body.split('\n')[0];
    if (!((first.startsWith('Dear Professor ') || first.startsWith('Dear Dr ')) && first.endsWith(',') && first.includes(last))) bad.push(`must start with "Dear Professor ${last},"`);
    const m = body.match(Core.BANNED); if (m) bad.push(`banned phrase "${m[0]}"`);
    const ms = (subject || '').match(new RegExp(Core.BANNED.source.replace('|\\[|\\]', ''), 'i')); if (ms) bad.push(`banned phrase in subject "${ms[0]}"`);
    for (const x of body.matchAll(/["“]([^"”]{12,})["”]/g)) if (!research.toLowerCase().includes(x[1].toLowerCase().replace(/[ .,]+$/, '').slice(0, 60))) bad.push(`quoted title not in the professor data: "${x[1].slice(0, 50)}"`);
    if (/best regards|sincerely|warm regards/i.test(body)) bad.push('do not add a sign-off');
    return bad;
  };

  /* ---------- GitHub client ---------- */
  Core.GH = function ({ token, repo, branch = 'main', fetchFn }) {
    const F = fetchFn || G.fetch.bind(G);
    const api = 'https://api.github.com';
    const req = async (path, opt = {}) => {
      const r = await F(api + path, { method: opt.method || 'GET', body: opt.body, cache: 'no-store', headers: {
        Authorization: 'Bearer ' + token, 'X-GitHub-Api-Version': '2022-11-28',
        Accept: opt.raw ? 'application/vnd.github.raw+json' : 'application/vnd.github+json', ...(opt.body ? { 'Content-Type': 'application/json' } : {}) } });
      if (r.status === 401) { const e = new Error('GitHub token rejected'); e.code = 401; throw e; }
      return r;
    };
    const self = {
      repo, branch, req,
      async getFile(p) {
        const r = await req(`/repos/${repo}/contents/${p}?ref=${branch}`);
        if (r.status === 404) return { text: '', sha: null };
        if (!r.ok) throw new Error(`GitHub ${r.status} reading ${p}`);
        const j = await r.json();
        if (j.content) return { text: Core.b64d(j.content), sha: j.sha };
        return { text: await self.getRaw(p), sha: j.sha };                // files over 1 MB
      },
      async getRaw(p) { const r = await req(`/repos/${repo}/contents/${p}?ref=${branch}`, { raw: true }); return r.ok ? r.text() : ''; },
      async putFile(p, text, sha, msg) {
        return req(`/repos/${repo}/contents/${p}`, { method: 'PUT', body: JSON.stringify({ message: msg, content: Core.b64e(text), sha: sha || undefined, branch }) });
      },
      /* read-modify-write with the file's SHA as a compare-and-swap; retried when someone else committed first */
      async edit(p, read, write, fn, msg, tries = 6) {
        for (let i = 0; i < tries; i++) {
          const f = await self.getFile(p); const data = read(f.text);
          const res = await fn(data); if (res === false) return { ok: true, changed: false, data };
          const r = await self.putFile(p, write(data), f.sha, msg);
          if (r.ok) return { ok: true, changed: true, data, result: res };
          if (![409, 422].includes(r.status)) return { ok: false, status: r.status, error: (await r.text()).slice(0, 200) };
          await new Promise(z => setTimeout(z, 300 + 400 * i));
        }
        return { ok: false, status: 409, error: 'kept conflicting with other updates' };
      },
      editTracker: (fn, msg) => self.edit('mailer/tracker.csv', Core.parseCSV, d => Core.toCSV(d.cols, d.rows), d => fn(d.rows, d.cols), msg + ' (phone)'),
      editJSON: (p, fn, msg) => self.edit(p, t => JSON.parse(t || '{}'), o => JSON.stringify(Core.sortKeys(o), null, 1), fn, msg + ' (phone)'),
      async dispatch(job) {
        const r = await req(`/repos/${repo}/actions/workflows/agent.yml/dispatches`, { method: 'POST', body: JSON.stringify({ ref: branch, inputs: { job } }) });
        return r.status === 204;
      },
      async runs(n = 5) { const r = await req(`/repos/${repo}/actions/runs?per_page=${n}&branch=${branch}`); return r.ok ? (await r.json()).workflow_runs || [] : []; },
    };
    return self;
  };

  /* ---------- prices ($ per million tokens: in, out, cache read, cache write) ---------- */
  Core.PRICES = { 'claude-opus-5-5': [4, 20, 0.20, 5], 'claude-sonnet-5-5': [2, 10, 0.10, 2.5], 'claude-haiku-5-5': [0.10, 0.50, 0.01, 0.125] };
  Core.cost = (model, u) => { const p = Core.PRICES[model] || Core.PRICES['claude-opus-5-5'];
    return ((u.input_tokens || 0) * p[0] + (u.output_tokens || 0) * p[1] + (u.cache_read_input_tokens || 0) * p[2] + (u.cache_creation_input_tokens || 0) * p[3]) / 1e6; };

  /* ---------- SSE stream parsing (Anthropic Messages API) ---------- */
  Core.SSE = function (onEvent) {
    let buf = '';
    return { push(chunk) { buf += chunk; let i; while ((i = buf.indexOf('\n')) >= 0) { const line = buf.slice(0, i).trim(); buf = buf.slice(i + 1);
      if (line.startsWith('data:')) { try { onEvent(JSON.parse(line.slice(5))); } catch (e) { /* ignore keepalives */ } } } },
      end() { if (buf.trim().startsWith('data:')) { try { onEvent(JSON.parse(buf.trim().slice(5))); } catch (e) {} } buf = ''; } };
  };

  /* One API call, streamed. Rebuilds content blocks (text, thinking + signature, tool_use with parsed input, others as-is). */
  Core.streamCall = async function ({ keys, body, fetchFn, onText, onSwitch }) {
    const F = fetchFn || G.fetch.bind(G);
    let lastErr = '';
    for (let k = 0; k < keys.length; k++) {
      const r = await F('https://api.anthropic.com/v1/messages', { method: 'POST', body: JSON.stringify(body), headers: {
        'x-api-key': keys[k], 'anthropic-version': '2023-06-01', 'content-type': 'application/json',
        'anthropic-dangerous-direct-browser-access': 'true', 'anthropic-beta': 'server-side-fallback-2026-07-01' } });
      if (!r.ok) {
        const t = await r.text(); lastErr = `API error ${r.status}: ${t.slice(0, 240)}`;
        const exhausted = [402, 429].includes(r.status) || ([400, 403].includes(r.status) && /credit balance|billing|spend limit|usage limit|quota/i.test(t));
        if (exhausted && k < keys.length - 1) { onSwitch && onSwitch(k + 1); continue; }
        throw new Error(lastErr);
      }
      const blocks = {}, partial = {}, usage = {}; let stop = null, err = null;
      const sse = Core.SSE(ev => {
        const t = ev.type;
        if (t === 'message_start') Object.assign(usage, (ev.message || {}).usage || {});
        else if (t === 'content_block_start') { blocks[ev.index] = JSON.parse(JSON.stringify(ev.content_block)); if (ev.content_block.type === 'tool_use') partial[ev.index] = ''; }
        else if (t === 'content_block_delta') {
          const b = blocks[ev.index], d = ev.delta;
          if (d.type === 'text_delta') { b.text = (b.text || '') + d.text; onText && onText(d.text); }
          else if (d.type === 'input_json_delta') partial[ev.index] += d.partial_json || '';
          else if (d.type === 'thinking_delta') b.thinking = (b.thinking || '') + d.thinking;
          else if (d.type === 'signature_delta') b.signature = d.signature;
        }
        else if (t === 'content_block_stop') { if (ev.index in partial) blocks[ev.index].input = JSON.parse(partial[ev.index] || '{}'); }
        else if (t === 'message_delta') { stop = (ev.delta || {}).stop_reason || stop; for (const [k2, v] of Object.entries(ev.usage || {})) if (typeof v === 'number') usage[k2] = v; }
        else if (t === 'error') err = (ev.error || {}).message || 'stream error';
      });
      if (r.body && r.body.getReader) {
        const rd = r.body.getReader(), dec = new TextDecoder();
        for (;;) { const { value, done } = await rd.read(); if (done) break; sse.push(dec.decode(value, { stream: true })); }
      } else sse.push(await r.text());
      sse.end();
      if (err) throw new Error(err);
      return { content: Object.keys(blocks).sort((a, b) => a - b).map(i => blocks[i]), stop, usage, keyIndex: k };
    }
    throw new Error(lastErr || 'no API key');
  };

  /* The agent loop: call, run tools, feed results back, until the model is done. */
  Core.chatTurn = async function ({ keys, model, system, tools, impl, messages, fetchFn, onText, onTool, onToolDone, onSwitch, maxLoops = 10 }) {
    const tot = { input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 };
    for (let loop = 0; loop < maxLoops; loop++) {
      const res = await Core.streamCall({ keys, fetchFn, onText, onSwitch, body: { model, max_tokens: 16000, stream: true, system, tools, messages,
        output_config: { effort: 'low' }, cache_control: { type: 'ephemeral' }, fallbacks: 'default' } });
      for (const k in tot) tot[k] += res.usage[k] || 0;
      messages.push({ role: 'assistant', content: res.content });
      if (res.stop === 'refusal') { onText && onText('\n(The model declined that request.)'); break; }
      if (res.stop === 'pause_turn') continue;
      const uses = res.content.filter(b => b.type === 'tool_use');
      if (res.stop !== 'tool_use' || !uses.length) break;
      const results = [];
      for (const b of uses) {
        onTool && onTool(b);
        let out, isErr = false;
        try { out = JSON.stringify(await impl[b.name](b.input || {})); } catch (e) { out = 'Error: ' + e.message; isErr = true; }
        onToolDone && onToolDone(b, !isErr);
        results.push({ type: 'tool_result', tool_use_id: b.id, content: String(out).slice(0, 14000), is_error: isErr });
      }
      messages.push({ role: 'user', content: results });
      onText && onText('\n\n');
    }
    return { usage: tot, cost: Core.cost(model, tot) };
  };

  /* ---------- the agent's tools, implemented on top of the GitHub repo ---------- */
  Core.TOOLS = [
    { name: 'overview', description: 'Counts by status, the three automation switches, the next scheduled emails, the last cloud runs and when each agent was last seen.', input_schema: { type: 'object', properties: {} } },
    { name: 'search_professors', description: 'Find professors by name, university, topic or status (new, researched, drafted, approved, sending, sent, replied, auto_reply, bounced, skip, needs_email). Results include each university\'s application deadline. Sorted by nearest deadline unless sort="newest".', input_schema: { type: 'object', properties: { query: { type: 'string' }, status: { type: 'string' }, limit: { type: 'integer' }, sort: { type: 'string', enum: ['deadline', 'newest'] } } } },
    { name: 'set_deadline', description: 'Record a university\'s PhD application deadline (YYYY-MM-DD) when the applicant tells you one. Professors with nearer deadlines are emailed first.', input_schema: { type: 'object', properties: { university: { type: 'string', description: 'exact university name as in the professor list' }, deadline: { type: 'string' }, source_url: { type: 'string' } }, required: ['university', 'deadline'] } },
    { name: 'get_professor', description: 'Everything about one professor: details, current draft, research notes (their verified recent papers) and any reply.', input_schema: { type: 'object', properties: { id: { type: 'string' } }, required: ['id'] } },
    { name: 'update_draft', description: 'Replace a draft email body (without the signature) and optionally its subject. Returns the automatic quality check. If it was approved, it goes back to "drafted" for re-approval.', input_schema: { type: 'object', properties: { id: { type: 'string' }, body: { type: 'string' }, subject: { type: 'string' } }, required: ['id', 'body'] } },
    { name: 'set_status', description: 'Set a status: approved (queue for sending), drafted (unapprove), skip, replied, new.', input_schema: { type: 'object', properties: { id: { type: 'string' }, status: { type: 'string', enum: ['approved', 'drafted', 'skip', 'replied', 'new'] } }, required: ['id', 'status'] } },
    { name: 'add_professor', description: 'Add a professor. The email must come from an official page or a document the applicant shared.', input_schema: { type: 'object', properties: { name: { type: 'string' }, university: { type: 'string' }, email: { type: 'string' }, country: { type: 'string', enum: ['USA', 'Australia'] }, homepage: { type: 'string' }, focus: { type: 'string' } }, required: ['name', 'university', 'email', 'country'] } },
    { name: 'set_email', description: 'Save the official email for a professor who is missing one (status needs_email); they then get researched and drafted.', input_schema: { type: 'object', properties: { id: { type: 'string' }, email: { type: 'string' } }, required: ['id', 'email'] } },
    { name: 'schedule', description: 'Upcoming send times (Dhaka time and the professor\'s local time).', input_schema: { type: 'object', properties: { limit: { type: 'integer' }, approved_only: { type: 'boolean' } } } },
    { name: 'run_job', description: 'Start a cloud job on GitHub: discover (collect new leads), daily (full daily update incl. drafts), replies (check inbox), selftest.', input_schema: { type: 'object', properties: { job: { type: 'string', enum: ['discover', 'daily', 'replies', 'selftest'] } }, required: ['job'] } },
    { name: 'set_switch', description: 'Turn autosend, autodiscover or auto_approve on/off. Only when the applicant explicitly asks in their latest message.', input_schema: { type: 'object', properties: { name: { type: 'string', enum: ['autosend', 'autodiscover', 'auto_approve'] }, on: { type: 'boolean' } }, required: ['name', 'on'] } },
    { name: 'activity', description: 'Recent lines of the shared activity log (both agents).', input_schema: { type: 'object', properties: { lines: { type: 'integer' } } } },
    { name: 'usage', description: 'Token usage and estimated API cost per day (chat, drafts, email lookup) recorded by the Mac and cloud agents.', input_schema: { type: 'object', properties: {} } },
  ];
  Core.LABEL = { overview: 'Reading the dashboard', search_professors: 'Searching professors', get_professor: 'Opening a professor', update_draft: 'Saving the draft',
    set_status: 'Updating status', add_professor: 'Adding a professor', set_email: 'Saving the email', schedule: 'Reading the schedule', run_job: 'Starting a cloud job',
    set_switch: 'Changing a switch', activity: 'Reading the activity log', usage: 'Reading token usage', set_deadline: 'Saving a deadline' };

  Core.makeTools = function (gh) {
    let DL = {};
    const rowsNow = async () => { const [t, d] = await Promise.all([gh.getRaw('mailer/tracker.csv'), gh.getRaw('mailer/deadlines.json')]); DL = JSON.parse(d || '{}'); return Core.parseCSV(t).rows; };
    const brief = r => ({ id: r.id, name: r.name, title: r.title, university: r.university, country: r.country, status: r.status, email: r.email, research_focus: r.research_focus,
      application_deadline: (DL[r.university] || {}).deadline || 'unknown', added_at: r.added_at, sent_at: r.sent_at, reply_at: r.reply_at });
    const urg = r => { const d = (DL[r.university] || {}).deadline || ''; return d && d >= new Date().toISOString().slice(0, 10) ? d : '9999'; };
    const need = (rows, id) => { const r = rows.find(x => x.id === id); if (!r) throw new Error(`no professor with id ${id}; use search_professors first`); return r; };
    return {
      async overview() {
        const [rows, sh, sc, runs] = await Promise.all([rowsNow(), gh.getRaw('mailer/shared.json'), gh.getRaw('mailer/schedule.json'), gh.runs(3)]);
        const s = JSON.parse(sh || '{}'), counts = {}; rows.forEach(r => counts[r.status] = (counts[r.status] || 0) + 1);
        return { counts, autosend: !!s.autosend, autodiscover: s.autodiscover !== false, auto_approve: !!s.auto_approve, agents_last_seen: s.runners || {},
          last_daily_update: s.last_daily, next: ((JSON.parse(sc || '{}').rows) || []).slice(0, 5).map(x => ({ name: x.name, university: x.university, status: x.status, dhaka: x.at })),
          cloud_runs: runs.map(r => ({ title: r.display_title, status: r.status, conclusion: r.conclusion, at: r.created_at })) };
      },
      async search_professors({ query = '', status = '', limit = 25, sort = 'deadline' }) {
        const q = query.toLowerCase(); const rs = (await rowsNow()).filter(r => (!status || r.status === status) && (!q || (r.name + ' ' + r.university + ' ' + r.research_focus + ' ' + r.match_area).toLowerCase().includes(q)));
        rs.sort(sort === 'newest' ? (a, b) => (b.added_at || '').localeCompare(a.added_at || '') : (a, b) => urg(a).localeCompare(urg(b)));
        return { total: rs.length, results: rs.slice(0, Math.min(limit || 25, 60)).map(brief) };
      },
      async get_professor({ id }) {
        const r = need(await rowsNow(), id);
        const [d, res, rep] = await Promise.all([gh.getRaw(`mailer/drafts/${id}.txt`), gh.getRaw(`mailer/research/${id}.txt`), gh.getRaw(`mailer/replies/${id}.txt`)]);
        return { professor: { ...brief(r), homepage: r.homepage, notes: r.notes, subject: r.subject, paper_used: r.paper_used, quality: r.quality, recruiting: r.recruiting }, draft: d, research: res.slice(0, 3000), reply: rep.slice(0, 3000) };
      },
      async update_draft({ id, body, subject }) {
        const rows = await rowsNow(); const r = need(rows, id);
        const old = await gh.getFile(`mailer/drafts/${id}.txt`);
        const sig = old.text.includes('\n\nBest regards') ? old.text.slice(old.text.indexOf('\n\nBest regards')) : '\n\nBest regards,\n';
        const clean = body.trim().split('\n\nBest regards')[0].trim();
        const probs = Core.checkDraft(clean, subject || r.subject, await gh.getRaw(`mailer/research/${id}.txt`), r.name.trim().split(/\s+/).pop());
        const w = await gh.putFile(`mailer/drafts/${id}.txt`, clean + sig, old.sha, `edit draft ${id} via chat (phone)`);
        if (!w.ok) throw new Error('could not save the draft (changed elsewhere), try again');
        const e = await gh.editTracker(rs => { const x = rs.find(y => y.id === id); if (!x) return false; if (subject) x.subject = subject.trim();
          x.quality = probs.length ? 'CHECK: ' + probs.join('; ') : 'ok'; if (x.status === 'approved') x.status = 'drafted'; }, `draft ${id} edited`);
        return { saved: e.ok, quality_check: probs.length ? probs : 'passed', status_reset: r.status === 'approved' };
      },
      async set_status({ id, status }) {
        const e = await gh.editTracker(rs => { const x = rs.find(y => y.id === id); if (!x) throw new Error('no professor ' + id);
          if (['sent', 'sending'].includes(x.status)) throw new Error('already ' + x.status + ', cannot change'); x.status = status; x.last_note = Core.stamp() + ' via phone chat'; }, `${status}: ${id}`);
        return { ok: e.ok, id, status };
      },
      async add_professor({ name, university, email, country, homepage = '', focus = '' }) {
        if (!/^[^@\s]+@[^@\s]+\.[a-z]{2,}$/i.test(email)) throw new Error('invalid email');
        const tzm = JSON.parse(await gh.getRaw('mailer/timezones.json') || '{"tz":{},"default":{}}');
        const tz = Object.entries(tzm.tz).find(([, us]) => us.includes(university))?.[0] || (tzm.default || {})[country] || (country === 'Australia' ? 'Australia/Sydney' : 'America/Chicago');
        const id = Core.mkid(name, university);
        const e = await gh.editTracker((rs, cols) => { if (rs.some(x => x.id === id || (x.email && x.email.toLowerCase() === email.toLowerCase()))) throw new Error('already in the list');
          const row = Object.fromEntries(cols.map(c => [c, ''])); Object.assign(row, { id, status: 'new', priority: '1', country, university, tz, name, email: email.toLowerCase(), homepage, research_focus: focus, added_at: Core.stamp(), source: 'added on phone' }); rs.push(row); }, `add ${name}`);
        return { ok: e.ok, id };
      },
      async set_email({ id, email }) {
        if (!/^[^@\s]+@[^@\s]+\.[a-z]{2,}$/i.test(email)) throw new Error('invalid email');
        const e = await gh.editTracker(rs => { const x = rs.find(y => y.id === id); if (!x) throw new Error('no professor ' + id); x.email = email.trim().toLowerCase(); x.status = 'new'; x.notes = 'email added on phone'; }, `email for ${id}`);
        return { ok: e.ok };
      },
      async schedule({ limit = 15, approved_only = false }) {
        const rows = (JSON.parse(await gh.getRaw('mailer/schedule.json') || '{}').rows) || [];
        return rows.filter(x => !approved_only || x.status === 'approved').slice(0, Math.min(limit || 15, 60)).map(x => ({ name: x.name, university: x.university, status: x.status, at: x.at, tz: x.tz }));
      },
      async run_job({ job }) { return { started: await gh.dispatch(job) }; },
      async set_deadline({ university, deadline, source_url = '' }) {
        if (!/^20\d\d-\d\d-\d\d$/.test(deadline)) throw new Error('deadline must be YYYY-MM-DD');
        const e = await gh.editJSON('mailer/deadlines.json', o => { o[university] = { ...(o[university] || {}), deadline, source_url, note: 'set by the applicant', checked: Core.stamp() }; }, `deadline ${university} ${deadline}`);
        return { ok: e.ok, university, deadline };
      },
      async set_switch({ name, on }) {
        const e = await gh.editJSON('mailer/shared.json', o => { o[name] = !!on; if (name === 'autosend' && on) delete o.autosend_stopped; }, `${name} ${on ? 'on' : 'off'}`);
        return { ok: e.ok, [name]: !!on };
      },
      async activity({ lines = 30 }) { return (await gh.getRaw('mailer/activity.log')).trim().split('\n').slice(-Math.min(lines || 30, 120)); },
      async usage() { return JSON.parse(await gh.getRaw('mailer/usage.json') || '{}'); },
    };
  };

  Core.systemPrompt = (profile, handbook, today) => `You are the copilot inside the PhD outreach app on the applicant's phone (see the profile below).
They are applying for fully funded PhDs. Two agents (their Mac and a GitHub cloud runner) find professors,
research them, draft emails, send approved emails at each professor's local morning, and track replies. All data lives in their private
GitHub repo; your tools read and change it directly, so they work while the Mac is off. Both agents pick up changes within minutes.

How to work:
- Be brief and concrete. Plain sentences or short "-" lists. No emojis, no headings. This is a phone screen.
- Look things up with tools; never guess a professor's details, emails, statuses or schedule.
- Change things (approve, skip, edit, add, run a job, switches) only when the applicant asks in their latest message; then say exactly what changed.
- You cannot send email. Approved emails go out automatically only while auto-send is on.
- Rewriting an email: get_professor first, write the new body yourself, save with update_draft, report the quality check.
  Rules: 90-140 words before the signature; open with their full name and why they are writing; quote one exact paper title that appears in the
  professor's research notes; one plain question; at most one number; no em dashes, no exclamation marks, never the GPA; describe roles and
  collaborations exactly as the profile states them.
- Attachments (screenshots, PDFs, text): read them carefully. Add professors from them only when asked, with emails visible in the attachment.
- Today is ${today} (Dhaka time).

Applicant profile (PROFILE.md):
${profile}

System handbook (AGENT_STATE.md):
${handbook}`;

  Core.attachmentBlocks = function (files) {
    return (files || []).map(f => {
      const data = String(f.data || '').split(',').pop();
      if (/^image\/(png|jpeg|gif|webp)$/.test(f.type)) return { type: 'image', source: { type: 'base64', media_type: f.type, data } };
      if (f.type === 'application/pdf' || /\.pdf$/i.test(f.name)) return { type: 'document', source: { type: 'base64', media_type: 'application/pdf', data }, title: f.name };
      if (/^text\//.test(f.type) || /\.(txt|md|csv|json|tex|bib)$/i.test(f.name)) return { type: 'text', text: `Attached file ${f.name}:\n` + Core.b64d(data).slice(0, 60000) };
      throw new Error(`${f.name}: use images, PDFs or text files`);
    });
  };

  G.Core = Core;
  if (typeof module !== 'undefined' && module.exports) module.exports = Core;
})(typeof window !== 'undefined' ? window : globalThis);
