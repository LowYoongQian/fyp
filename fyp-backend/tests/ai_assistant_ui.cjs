// AI Assistant web UI (BR-06): the real Chatbot and AuthProvider in the Vite dev server, with the axios adapter
// answering /query/* from synthetic fixtures. No backend, model or network is involved: every other origin is aborted.
// Run: start Vite for fyp_web on 127.0.0.1:5187, then `node fyp-backend/tests/ai_assistant_ui.cjs`.
const path = require('path');
const { chromium, expect, localUrl } = require('../../qa/browser.cjs');

(async () => {
  const url = localUrl(process.env.FYP_TEST_WEB_URL || 'http://127.0.0.1:5187');
  const origin = new URL(url).origin;
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    await page.route('**/*', route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    await page.route('**/ai-assistant-test', route => route.fulfill({ contentType: 'text/html', body: '<div id="root" style="height:100vh;display:flex"></div>' }));
    page.on('dialog', dialog => dialog.accept());
    await page.goto(url + '/ai-assistant-test');
    await page.evaluate(async () => {
      sessionStorage.setItem('auth_token', 'synthetic-token');
      sessionStorage.setItem('auth_user', JSON.stringify({ user_id: 'qa-lecturer', role: 'lecturer', email: 'qa@test.invalid' }));
      const refresh = (await import('/@react-refresh')).default;
      refresh.injectIntoGlobalHook(window);
      window.$RefreshReg$ = () => {};
      window.$RefreshSig$ = () => type => type;
      window.__vite_plugin_react_preamble_installed__ = true;
      const React = (await import('/node_modules/.vite/deps/react.js')).default;
      const { createRoot } = (await import('/node_modules/.vite/deps/react-dom_client.js')).default;
      await import('/src/index.css');
      const { api } = await import('/src/services/api.ts');
      const { AuthProvider } = await import('/src/context/AuthContext.tsx');
      const { Chatbot } = await import('/src/pages/staff/Chatbot.tsx');
      const table = {
        columns: [{ key: 'name', label: 'Student' }, { key: 'code', label: 'Student ID' }, { key: 'rate', label: 'Attendance' }],
        rows: [['Synthetic Bravo', 'ST9000002', 50.0], ['Synthetic Alpha', 'ST9000001', 33.3]], total: 8, truncated: true, sort: 'attendance lowest first',
      };
      const scope = { semester: 'QA Term', courses: ['QA101'], groups: ['G1', 'G3'] };
      window.__calls = [];
      let asked = 0;
      api.defaults.adapter = async config => {
        const call = `${config.method.toUpperCase()} ${config.url}`;
        window.__calls.push(call);
        const ok = (data, headers = { 'content-type': 'application/json' }) => ({ data, status: 200, statusText: 'OK', headers, config });
        if (config.url === '/auth/me') return ok({ user_id: 'qa-lecturer', role: 'lecturer', email: 'qa@test.invalid' });
        if (config.url === '/query/history') return ok({
          session_id: 'saved-1', has_more: false, next_cursor: null, suggestions: [],
          messages: [
            { id: 'm1', role: 'user', content: 'Show students below 40% attendance in QA101', created_at: '2026-11-28T01:00:00' },
            { id: 'm2', role: 'assistant', content: '1 student is below 40% attendance in QA101, lowest first:\n\n1. Synthetic Alpha (ST9000001) — 33.3%', created_at: '2026-11-28T01:00:00',
              payload: { table: { ...table, rows: [table.rows[1]], total: 1, truncated: false }, scope } },
          ],
        });
        if (config.url === '/query/natural') {
          asked += 1;
          const events = asked === 1
            ? [{ type: 'step', text: 'Understood with built-in rules' },
               { type: 'answer', answer: '8 students are below 80% attendance in QA101, lowest first:\n\n1. Synthetic Alpha (ST9000001) — 33.3%\n2. Synthetic Bravo (ST9000002) — 50.0%\n\nSuggested next step: consider contacting these students.',
                 success: true, row_count: 8, session_id: 'saved-1', suggestions: [], steps: ['Understood with built-in rules'], request_id: 'aaaaaaaa-0000-4000-8000-000000000001', table, scope }]
            : [{ type: 'error', status: 503, detail: 'Current attendance data is temporarily unavailable.', request_id: 'bbbbbbbb-1111-4111-8111-000000000002' }];
          return ok(events.map(event => JSON.stringify(event)).join('\n') + '\n', { 'content-type': 'application/x-ndjson' });
        }
        if (config.url === '/query/sessions') return ok({ items: [{ id: 'saved-1', title: 'Show students below 40% attendance', updated_at: '2026-11-28T01:00:00' }], has_more: false, next_cursor: null });
        if (config.method === 'delete' && config.url === '/query/sessions/saved-1') return { data: '', status: 204, statusText: 'No Content', headers: {}, config };
        if (config.method === 'get') return ok({});   // account preferences read by AuthProvider; not under test
        throw new Error(`Unexpected mock request ${call}`);
      };
      createRoot(document.getElementById('root')).render(React.createElement(AuthProvider, null, React.createElement(Chatbot)));
    });

    // E2E-08: a reopened chat shows the stored table, not a re-parsed text answer.
    const restored = page.locator('[data-answer-table]').first();
    await expect(restored.getByRole('cell', { name: 'Synthetic Alpha' })).toBeVisible();
    await expect(restored).toContainText('1 row.');
    await expect(restored).toContainText('Scope: QA Term · QA101 · G1, G3.');

    // E2E-01: a new answer renders as a table with its truncation note and scope line, and the advice stays visible.
    await page.getByPlaceholder(/Query database/).fill('Show students below 80% attendance in QA101');
    await page.getByRole('button', { name: 'Send message' }).click();
    const answer = page.locator('[data-answer-table]').nth(1);
    await expect(answer).toContainText('Showing 2 of 8 rows. Ask a narrower question to see the rest.');
    await expect(page.getByText('Suggested next step: consider contacting these students.')).toBeVisible();
    await expect(page.getByText('8 students are below 80% attendance in QA101, lowest first:')).toBeVisible();
    await expect(answer.getByRole('cell', { name: '50.0%' })).toBeVisible();
    // Client-side sort only reorders the rows already shown.
    const firstName = () => answer.locator('tbody tr').first().locator('td').first().textContent();
    expect(await firstName()).toBe('Synthetic Bravo');
    await answer.getByRole('button', { name: 'Attendance' }).click();
    expect(await firstName()).toBe('Synthetic Alpha');
    await expect(answer.getByRole('columnheader', { name: 'Attendance' })).toHaveAttribute('aria-sort', 'ascending');
    await answer.getByRole('button', { name: 'Attendance' }).click();
    expect(await firstName()).toBe('Synthetic Bravo');

    await page.screenshot({ path: path.join(__dirname, 'artifacts', 'ai_assistant_ui_table.png'), fullPage: true });

    // E2E-06: a failure shows the correlation reference so it can be found in the ai_trace log.
    await page.getByPlaceholder(/Query database/).fill('Show average attendance for QA101');
    await page.getByRole('button', { name: 'Send message' }).click();
    await expect(page.getByText('Current attendance data is temporarily unavailable. (Reference: bbbbbbbb)')).toBeVisible();

    // E2E-05: the owner deletes a saved chat; it leaves the list and its open tab closes.
    await page.getByRole('button', { name: 'Saved chats' }).click();
    await page.getByRole('button', { name: 'Delete saved chat Show students below 40% attendance' }).click();
    await expect(page.getByText('Saved chat deleted.')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Delete saved chat Show students below 40% attendance' })).toHaveCount(0);
    const calls = await page.evaluate(() => window.__calls);
    if (!calls.includes('DELETE /query/sessions/saved-1')) throw new Error('Delete request was not sent: ' + calls.join(', '));
    await page.screenshot({ path: path.join(__dirname, 'artifacts', 'ai_assistant_ui.png'), fullPage: true });
    console.log('PASS AI Assistant UI: restored and live tables, truncation and scope, client sort, error reference, saved-chat delete.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
