// Tests for android/assets/core.js.  Run: GH_TOKEN=... [CLAUDE_KEY=...] node android/tests/test_core.mjs
// Live GitHub tests write ONLY to a temporary branch (app-test-<time>) that is deleted at the end.
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const Core = require('../assets/core.js');
const ROOT = new URL('../../', import.meta.url).pathname;
let pass = 0, fail = 0;
const ok = (c, name, extra = '') => { if (c) { pass++; console.log('  ✓', name); } else { fail++; console.log('  ✗', name, extra); } };
const section = s => console.log('\n' + s);

// ---------- 1. CSV must round-trip the real tracker byte for byte ----------
section('CSV');
const real = readFileSync(ROOT + 'mailer/tracker.csv', 'utf8');
const p = Core.parseCSV(real);
ok(Core.toCSV(p.cols, p.rows) === real, `real tracker.csv round-trips exactly (${p.rows.length} rows, ${real.length} bytes)`);
const tricky = 'id,notes,x\r\na1,"has, comma",\r\na2,"has ""quotes""",z\r\na3,"multi\r\nline",\r\na4,,\r\n';
const t2 = Core.parseCSV(tricky);
ok(Core.toCSV(t2.cols, t2.rows) === tricky, 'quotes, commas, newlines and empty fields round-trip');
ok(t2.rows[2].notes === 'multi\r\nline' && t2.rows[1].notes === 'has "quotes"', 'tricky values parsed correctly');
ok(Core.b64d(Core.b64e('Türkiye — 研究 ✓')) === 'Türkiye — 研究 ✓', 'UTF-8 base64 round-trip');

// ---------- 2. draft quality check ----------
section('Draft check');
const res = 'RECENT PAPERS:\n- "A Fictional Study of Routing Attention for Unit Tests" (2026)';
const good = 'Dear Professor Example,\n\nI read "A Fictional Study of Routing Attention for Unit Tests" ' + 'word '.repeat(100);
ok(Core.checkDraft(good, 'Prospective PhD student (Fall 2027)', res, 'Example').length === 0, 'good draft passes');
ok(Core.checkDraft(good.replace('A Fictional', 'A Different'), 's', res, 'Example').some(x => x.includes('quoted title')), 'invented title caught');
ok(Core.checkDraft(good + ' I am passionate!', 's', res, 'Example').some(x => x.includes('banned')), 'banned phrase caught');
ok(Core.checkDraft(good, '[Prospective PhD Student - Fall 2027]', res, 'Example').length === 0, 'square brackets allowed in subject');

// ---------- 3. streaming + agent loop with a simulated API ----------
section('Chat engine (simulated API)');
const sse = evs => evs.map(e => 'event: x\ndata: ' + JSON.stringify(e) + '\n\n').join('');
const turn1 = sse([{ type: 'message_start', message: { usage: { input_tokens: 100, cache_read_input_tokens: 50 } } },
  { type: 'content_block_start', index: 0, content_block: { type: 'thinking', thinking: '', signature: '' } },
  { type: 'content_block_delta', index: 0, delta: { type: 'signature_delta', signature: 'SIG' } }, { type: 'content_block_stop', index: 0 },
  { type: 'content_block_start', index: 1, content_block: { type: 'text', text: '' } },
  { type: 'content_block_delta', index: 1, delta: { type: 'text_delta', text: 'Checking.' } }, { type: 'content_block_stop', index: 1 },
  { type: 'content_block_start', index: 2, content_block: { type: 'tool_use', id: 'tu1', name: 'search_professors', input: {} } },
  { type: 'content_block_delta', index: 2, delta: { type: 'input_json_delta', partial_json: '{"query":"Syd' } },
  { type: 'content_block_delta', index: 2, delta: { type: 'input_json_delta', partial_json: 'ney"}' } }, { type: 'content_block_stop', index: 2 },
  { type: 'message_delta', delta: { stop_reason: 'tool_use' }, usage: { output_tokens: 20 } }]);
const turn2 = sse([{ type: 'message_start', message: { usage: { input_tokens: 10 } } },
  { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } },
  { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: 'Found 2.' } }, { type: 'content_block_stop', index: 0 },
  { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 5 } }]);
function streamResp(text, chunk = 7) {           // deliver in tiny chunks to test lines split across reads
  const enc = new TextEncoder().encode(text); let i = 0;
  return { ok: true, status: 200, body: { getReader: () => ({ read: async () => i >= enc.length ? { done: true } : { done: false, value: enc.slice(i, i += chunk) } }) } };
}
const sent = []; let call = 0;
const fakeFetch = async (url, opt) => { sent.push({ key: opt.headers['x-api-key'], body: JSON.parse(opt.body) }); call++;
  if (opt.headers['x-api-key'] === 'K1') return { ok: false, status: 429, text: async () => '{"error":{"type":"rate_limit_error"}}' };
  return streamResp(call <= 2 ? turn1 : turn2); };
let text = '', tools = [], switched = -1;
const msgs = [{ role: 'user', content: 'which sydney profs?' }];
const out = await Core.chatTurn({ keys: ['K1', 'K2'], model: 'claude-opus-5-5', system: 'S', tools: Core.TOOLS, messages: msgs, fetchFn: fakeFetch,
  impl: { search_professors: async ({ query }) => ({ total: 2, query }) }, onText: d => text += d, onTool: b => tools.push(b.name), onSwitch: k => switched = k });
ok(switched === 1 && sent[0].key === 'K1' && sent[1].key === 'K2', 'rate-limited key 1 → switches to key 2');
ok(tools.join() === 'search_professors', 'tool call detected');
ok(msgs[1].content[2].input.query === 'Sydney', 'tool input rebuilt from split JSON chunks');
ok(msgs[1].content[0].signature === 'SIG', 'thinking block signature preserved for the next request');
ok(msgs[2].content[0].type === 'tool_result' && JSON.parse(msgs[2].content[0].content).query === 'Sydney', 'tool result sent back');
ok(text.includes('Checking.') && text.includes('Found 2.'), 'streamed text delivered');
ok(out.usage.input_tokens === 110 && out.usage.output_tokens === 25 && out.usage.cache_read_input_tokens === 50, 'token usage summed across calls');
ok(Math.abs(out.cost - (110 * 4 + 25 * 20 + 50 * 0.2) / 1e6) < 1e-12, 'cost estimate correct');
const req = sent[1].body;
ok(req.stream && req.fallbacks === 'default' && req.cache_control.type === 'ephemeral' && req.output_config.effort === 'low', 'request has streaming, fallbacks, caching, effort');
let threw = ''; try { await Core.streamCall({ keys: ['K1'], body: {}, fetchFn: fakeFetch }); } catch (e) { threw = e.message; }
ok(threw.includes('429'), 'single exhausted key reports the error');
const att = Core.attachmentBlocks([{ name: 'a.png', type: 'image/png', data: 'data:image/png;base64,AAAA' }, { name: 'p.pdf', type: 'application/pdf', data: 'data:application/pdf;base64,BBBB' }, { name: 'n.txt', type: 'text/plain', data: 'data:text/plain;base64,' + Core.b64e('hello') }]);
ok(att[0].type === 'image' && att[0].source.data === 'AAAA' && att[1].type === 'document' && att[2].text.endsWith('hello'), 'attachments become image / document / text blocks');

// ---------- 4. live GitHub on a temporary branch ----------
const TOKEN = process.env.GH_TOKEN, REPO = process.env.GH_REPO || 'your-username/outreach-agent';
if (TOKEN) {
  section('GitHub (temporary test branch)');
  const H = { Authorization: 'Bearer ' + TOKEN, Accept: 'application/vnd.github+json', 'Content-Type': 'application/json' };
  const mainSha = (await (await fetch(`https://api.github.com/repos/${REPO}/git/ref/heads/main`, { headers: H })).json()).object.sha;
  const BR = 'app-test-' + Date.now();
  const mk = await fetch(`https://api.github.com/repos/${REPO}/git/refs`, { method: 'POST', headers: H, body: JSON.stringify({ ref: 'refs/heads/' + BR, sha: mainSha }) });
  ok(mk.status === 201, 'created ' + BR);
  try {
    const g = Core.GH({ token: TOKEN, repo: REPO, branch: BR });
    const before = await g.getRaw('mailer/tracker.csv');
    const rows0 = Core.parseCSV(before).rows; const a = rows0.find(r => r.status === 'researched'), b = rows0.filter(r => r.status === 'researched')[1];
    // two edits at the same moment from "two phones": both must land (SHA compare-and-swap + retry)
    const [e1, e2] = await Promise.all([g.editTracker(rs => { rs.find(r => r.id === a.id).notes = 'TEST-A'; }, 'test A'), g.editTracker(rs => { rs.find(r => r.id === b.id).notes = 'TEST-B'; }, 'test B')]);
    const after = Core.parseCSV(await g.getRaw('mailer/tracker.csv')).rows;
    ok(e1.ok && e2.ok && after.find(r => r.id === a.id).notes === 'TEST-A' && after.find(r => r.id === b.id).notes === 'TEST-B', 'two simultaneous edits both saved (no lost update)');
    const changed = (await g.getRaw('mailer/tracker.csv')).split('\r\n').filter((l, i) => l !== before.split('\r\n')[i]).length;
    ok(changed === 2, `only the 2 edited rows changed in the file (${changed})`);
    const t = Core.makeTools(g);
    const ov = await t.overview({}); ok(ov.counts && typeof ov.autosend === 'boolean', 'tool overview');
    const sr = await t.search_professors({ query: 'Rutgers' }); ok(sr.total > 0, `tool search_professors (${sr.total} at Rutgers)`);
    const gp = await t.get_professor({ id: 'ruixiangtang_rutgersuni' }); ok(gp.draft.includes('Dear Professor Example') && gp.research.includes('RECENT PAPERS'), 'tool get_professor (draft + research)');
    const ud = await t.update_draft({ id: 'ruixiangtang_rutgersuni', body: 'Dear Professor Example,\n\nToo short.' });
    ok(ud.saved && Array.isArray(ud.quality_check), 'tool update_draft saves and reports the check');
    const d2 = await g.getRaw('mailer/drafts/ruixiangtang_rutgersuni.txt'); ok(d2.startsWith('Dear Professor Example,\n\nToo short.') && d2.includes('Best regards'), 'signature kept after a chat edit');
    const ss = await t.set_status({ id: a.id, status: 'skip' }); ok(ss.ok, 'tool set_status');
    const ap = await t.add_professor({ name: 'Test Person', university: 'University of Sydney', email: 'test.person@sydney.edu.au', country: 'Australia', focus: 'test' });
    const rowsT = Core.parseCSV(await g.getRaw('mailer/tracker.csv')).rows; const tp = rowsT.find(r => r.id === ap.id);
    ok(ap.ok && tp && tp.tz === 'Australia/Sydney' && tp.status === 'new', 'tool add_professor (timezone filled in)');
    let dup = ''; try { await t.add_professor({ name: 'Test Person', university: 'University of Sydney', email: 'test.person@sydney.edu.au', country: 'Australia' }); } catch (e) { dup = e.message; }
    ok(dup.includes('already'), 'duplicate professor refused');
    const sw = await t.set_switch({ name: 'auto_approve', on: true }); const sh = JSON.parse(await g.getRaw('mailer/shared.json'));
    ok(sw.ok && sh.auto_approve === true, 'tool set_switch writes shared.json');
    const sc = await t.schedule({ limit: 3 }); ok(Array.isArray(sc), 'tool schedule');
    const ac = await t.activity({ lines: 5 }); ok(ac.length > 0, 'tool activity');
    const us = await t.usage({}); ok(typeof us === 'object', 'tool usage');
    let bad = ''; try { await t.set_status({ id: 'nope_nope', status: 'skip' }); } catch (e) { bad = e.message; } ok(bad.includes('no professor'), 'unknown id gives a clear error');

    // ---------- 5. real Claude call driving the tools (optional) ----------
    if (process.env.CLAUDE_KEY) {
      section('Claude (live, tools on the test branch)');
      const m = [{ role: 'user', content: 'How many professors are at Rutgers University? Use the tools, then answer in one short sentence.' }];
      const used = []; let txt = '';
      const r = await Core.chatTurn({ keys: [process.env.CLAUDE_KEY], model: process.env.CHAT_MODEL || 'claude-haiku-5-5', system: Core.systemPrompt('profile', 'handbook', 'today'),
        tools: Core.TOOLS, impl: t, messages: m, onText: d => txt += d, onTool: b => used.push(b.name) });
      ok(used.includes('search_professors') || used.includes('overview'), 'model used a tool: ' + used.join(','));
      ok(/\d/.test(txt), 'model answered with a number: ' + txt.trim().slice(0, 120).replace(/\n/g, ' '));
      ok(r.usage.output_tokens > 0 && r.cost > 0, `usage reported (${r.usage.input_tokens} in / ${r.usage.output_tokens} out, $${r.cost.toFixed(4)})`);
    }
  } finally {
    const del = await fetch(`https://api.github.com/repos/${REPO}/git/refs/heads/${BR}`, { method: 'DELETE', headers: H });
    ok(del.status === 204, 'deleted test branch');
  }
}
console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
