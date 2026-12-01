// AI Assistant end-to-end on the real stack: the real React app (Vite), the real FastAPI backend and a freshly
// migrated synthetic PostgreSQL database with synthetic accounts (ai_assistant_e2e_server.py). Only the external
// planner is a scripted stand-in inside that backend; no backend route is mocked and every non-loopback request is
// aborted. Run: start the server script, start Vite for fyp_web on 127.0.0.1:5183 with
// VITE_API_BASE_URL=http://127.0.0.1:58010, then `node fyp-backend/tests/ai_assistant_e2e.cjs`.
const fs = require('fs');
const path = require('path');
const { chromium, expect, localUrl } = require('../../qa/browser.cjs');

const fixture = JSON.parse(fs.readFileSync(path.join(__dirname, '../../qa/.runtime/ai_e2e_fixture.json'), 'utf8'));
const web = localUrl(process.env.FYP_TEST_WEB_URL || 'http://127.0.0.1:5183');
const shots = path.join(__dirname, 'artifacts');
const REAL = /\bali\b|hassan|\bben\b|\blim\b|\bchen\b|\bwei\b|\bdana\b|\braj\b|st\d{7}/i;
const lines = file => fs.existsSync(file) ? fs.readFileSync(file, 'utf8').trim().split('\n').filter(Boolean).map(l => JSON.parse(l)) : [];
const check = (ok, message) => { if (!ok) throw new Error(message); };

async function login(browser, staffId) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  await page.route('**/*', route => ['127.0.0.1', 'localhost'].includes(new URL(route.request().url()).hostname) ? route.continue() : route.abort());
  page.on('dialog', dialog => dialog.accept());
  await page.goto(web + '/login');
  await expect(page.getByLabel(/Email or (student|staff) ID/)).toBeVisible({ timeout: 20000 });
  const toStaff = page.getByRole('button', { name: 'Switch to Staff Portal' });
  if (await toStaff.isVisible()) await toStaff.click();
  await page.getByLabel('Email or staff ID').fill(staffId);
  await page.getByPlaceholder('••••••••').fill(fixture.password);
  await page.locator('button[type="submit"]').click();
  await page.getByText('AI Assistant', { exact: true }).first().click();
  await expect(page.getByPlaceholder(/Query database/)).toBeVisible({ timeout: 20000 });
  return page;
}

async function ask(page, question) {
  await page.getByPlaceholder(/Query database/).locator('visible=true').fill(question);  // one input per open tab
  const [response] = await Promise.all([
    page.waitForResponse(r => /\/query\/(natural|temporary)$/.test(new URL(r.url()).pathname) && r.request().method() === 'POST', { timeout: 30000 }),
    page.getByRole('button', { name: 'Send message' }).locator('visible=true').click(),
  ]);
  const events = (await response.text()).trim().split('\n').map(line => JSON.parse(line));
  const event = events[events.length - 1];
  const shown = (event.answer || event.detail || '').split('\n')[0].slice(0, 60);
  if (shown) await expect(page.getByText(shown, { exact: false }).last()).toBeVisible({ timeout: 15000 });
  console.log(`  Q: ${question}\n  -> [${event.type}] ${(event.answer || event.detail || '').replace(/\n/g, ' | ').slice(0, 160)}`);
  return { ...event, header: response.headers()['x-request-id'] };
}

const apiGet = async (page, url) => {
  const token = await page.evaluate(() => sessionStorage.getItem('auth_token'));
  const response = await page.request.get(fixture.api + url, { headers: { Authorization: `Bearer ${token}` } });
  return { status: response.status(), body: response.status() === 200 ? await response.json() : null };
};

(async () => {
  const identity = await (await fetch(fixture.api + '/qa/environment')).json();
  check(identity.synthetic_only === true && identity.database === fixture.database, 'Refusing a backend without the synthetic identity');
  const browser = await chromium.launch();
  try {
    // E2E-A1 lecturer login and assistant access.
    const page = await login(browser, fixture.lecturer);

    // E2E-A2 deterministic database query: answered by the built-in rules, no planner call.
    const count = await ask(page, 'How many students are in CS101?');
    check(count.type === 'answer' && /\b4\b/.test(count.answer) && count.steps.includes('Understood with built-in rules'), 'deterministic count');
    check(lines(fixture.calls).length === 0, 'the rule-answered question reached the planner');

    // E2E-A3/A4 LLM-planned database query with a structured table (rows from the database, not the model).
    const low = await ask(page, 'Which students in CS101 are struggling to come to class lately?');
    check(low.type === 'answer' && low.table && JSON.stringify(low.table.rows.map(r => r[0])) === '["Chen Wei","Ali Hassan"]', 'planned table rows');
    const table = page.locator('[data-answer-table]').last();
    await expect(table.getByRole('cell', { name: 'Chen Wei' })).toBeVisible();
    await expect(table.getByRole('cell', { name: '50.0%' })).toBeVisible();
    await expect(table.getByRole('cell', { name: '66.7%' })).toBeVisible();
    await expect(table.getByRole('cell', { name: 'Ben Lim' })).toHaveCount(0);
    check(lines(fixture.calls).length === 1, 'one planner call for the planned question');

    // E2E-A5 stateless questions in one saved chat (D16): a follow-up is asked to be complete, a pronoun is asked,
    // and a complete question about another student is answered on its own.
    const ali = await ask(page, 'Is Ali Hassan doing ok in class lately?');
    check(/Ali Hassan/.test(ali.answer) && /66\.7/.test(ali.answer), 'aliased student answer');
    const fragment = await ask(page, 'And how many classes did he miss?');
    check(/^Each question is answered on its own/.test(fragment.answer) && !/Ali Hassan/.test(fragment.answer), 'a follow-up is asked to be complete');
    const pronoun = await ask(page, 'How many classes did he miss?');
    check(/^Which student do you mean\?/.test(pronoun.answer) && !/Ali Hassan/.test(pronoun.answer), 'a pronoun is asked, not resolved');
    const ben = await ask(page, 'How many classes did Ben Lim miss?');
    check(/Ben Lim/.test(ben.answer) && !/Ali Hassan/.test(ben.answer), 'a complete question about another student');
    await page.screenshot({ path: path.join(shots, 'ai_assistant_e2e_chat.png'), fullPage: true });

    // E2E-A9 provider failure: nothing saved, the reference shown matches the response header and the trace record.
    const failed = await ask(page, 'Summarise how the class is trending lately');
    check(failed.type === 'answer' && failed.success === false && failed.request_id && failed.header === failed.request_id, 'failure carries its request id');
    await expect(page.getByText(`(Reference: ${failed.request_id.slice(0, 8)})`)).toBeVisible();
    const record = lines(fixture.trace).find(r => r.request_id === failed.request_id);
    check(record && record.error_category === 'provider_error' && record.persisted === false && record.external_calls === 1, 'trace of the failure');

    // E2E-A7 saved chat restoration (failed exchange absent) and deletion.
    await page.reload();
    await expect(page.getByText('Ben Lim (ST2000002) missed classes:')).toBeVisible({ timeout: 20000 });
    await expect(page.locator('[data-answer-table]').last().getByRole('cell', { name: '100.0%' })).toBeVisible();  // stored table
    await expect(page.getByText('How many classes did Ben Lim miss?')).toBeVisible();
    await expect(page.getByText('Summarise how the class is trending lately')).toHaveCount(0);
    const saved = await apiGet(page, '/query/sessions');
    check(saved.status === 200 && saved.body.items.length === 1, 'exactly one saved chat');
    await page.getByRole('button', { name: 'Saved chats' }).click();
    await page.getByRole('button', { name: `Delete saved chat ${saved.body.items[0].title}` }).click();
    await expect(page.getByText('Saved chat deleted.')).toBeVisible();
    check((await apiGet(page, '/query/sessions')).body.items.length === 0, 'deleted chat still listed');
    const history = await apiGet(page, `/query/history?session_id=${saved.body.items[0].id}`);
    check(history.status !== 200 || !(history.body.messages || []).length, 'deleted chat history still readable');

    // E2E-A8 temporary chat: answered, never saved.
    await page.getByRole('button', { name: 'Temporary chat' }).click();
    const temporary = await ask(page, 'How many students are in CS101?');
    check(temporary.type === 'answer' && /\b4\b/.test(temporary.answer), 'temporary answer');
    check((await apiGet(page, '/query/sessions')).body.items.length === 0, 'temporary chat was saved');
    await page.screenshot({ path: path.join(shots, 'ai_assistant_e2e_temporary.png'), fullPage: true });

    // E2E-A6 unauthorised group and student for a tutor of G1 only: refused, no other group's data, no call.
    const before = lines(fixture.calls).length;
    const tutor = await login(browser, fixture.tutor);
    // The group question carries no student data, so it may be planned; the scope check refuses it in the handler.
    const group = await ask(tutor, 'Show attendance for G2 in CS101');
    check(lines(fixture.calls).length === before + 1, 'the group question was planned once');
    check(!/Chen Wei|Dana Raj|50\.0|100\.0/.test(group.answer || '') && !(group.table && group.table.rows.length), 'tutor saw another group');
    const outside = await ask(tutor, 'Is Chen Wei doing ok in class lately?');
    check(outside.answer === 'I could not find that student in your current courses.', 'out-of-scope student');
    check(lines(fixture.calls).length === before + 1, 'the out-of-scope student question reached the planner');
    await tutor.screenshot({ path: path.join(shots, 'ai_assistant_e2e_tutor.png'), fullPage: true });

    // Everything the planner received: the application's own system prompt and masked text only.
    const calls = lines(fixture.calls);
    check(calls.length === 4 && calls.every(c => c.app_system_prompt && !REAL.test(c.user)), 'planner payloads: ' + JSON.stringify(calls));
    check(calls.some(c => /student_1/i.test(c.user)), 'the student alias was sent');
    const traces = lines(fixture.trace);
    check(traces.length === 10 && !traces.some(t => REAL.test(JSON.stringify(t))), 'trace records carry no names');
    console.log(`PASS AI Assistant E2E: ${traces.length} requests traced, ${calls.length} planner calls, database ${fixture.database}.`);
  } catch (error) {
    for (const [i, open] of browser.contexts().flatMap(c => c.pages()).entries()) {
      await open.screenshot({ path: path.join(shots, `ai_assistant_e2e_failure_${i}.png`), fullPage: true }).catch(() => {});
    }
    throw error;
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
