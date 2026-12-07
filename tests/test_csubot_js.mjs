// Runs the real csubot.js against a small stand-in page and a fake /chat.
//
//     node tests/test_csubot_js.mjs
//
// Checks: the chat is kept in sessionStorage (and an old localStorage copy is
// discarded), /chat gets the CSRF header, only the latest turns are posted,
// the reply is read correctly however the network cuts it into chunks, text
// from the model cannot add attributes to a link, and the sources and rating
// buttons under an answer.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const SOURCE = fs.readFileSync(path.join(ROOT, 'csubot.js'), 'utf8');
const SESSION_SOURCE = fs.readFileSync(path.join(ROOT, 'session-history.js'), 'utf8');
const SESSION_ID = 'first-sign-in';
const CHAT_KEY = 'csubot_chat:' + SESSION_ID;
const TOKEN = 'a'.repeat(64);

function element() {
  return {
    style: {}, children: [], listeners: {}, value: '', innerHTML: '', textContent: '',
    scrollTop: 0, scrollHeight: 0, disabled: false,
    attributes: {},
    appendChild(child) { this.children.push(child); },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    focus() {},
  };
}

function storage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: key => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => { data.set(key, String(value)); },
    removeItem: key => { data.delete(key); },
    get length() { return data.size; },
    key: i => [...data.keys()][i],
  };
}

// A page with csubot.js loaded. `reply` decides what /chat answers.
function page({ prefix = '', local = {}, session = {}, sessionId = SESSION_ID, chatPage = true, reply } = {}) {
  const ids = {};
  for (const id of ['messages', 'userInput', 'sendBtn', 'stopBtn', 'clearBtn', 'emptyState', 'errorToast', 'srStatus']) ids[id] = element();
  ids.stopBtn.hidden = true;
  const logoutForm = element();
  const requests = [];
  const window = { addEventListener() {}, CSUBOT_PREFIX: prefix, location: { href: prefix + '/' } };
  const context = vm.createContext({
    window,
    document: {
      currentScript: { dataset: { session: sessionId } },
      getElementById: id => ids[id],
      createElement: () => element(),
      querySelector: selector => {
        if (selector.startsWith('meta')) return { content: TOKEN };
        if (selector.startsWith('form')) return logoutForm;
        return null;
      },
    },
    localStorage: storage(local),
    sessionStorage: storage(session),
    fetch: async (url, options) => {
      requests.push({ url, options, body: JSON.parse(options.body) });
      return reply(requests.length, url, options);
    },
    console: { error() {}, log() {} },
    setTimeout: () => 0,
    AbortController, TextDecoder, Uint8Array, JSON, Error, SyntaxError, Math,
  });
  vm.runInContext(SESSION_SOURCE, context);
  if (chatPage) vm.runInContext(SOURCE, context);
  const run = code => vm.runInContext(code, context);
  return {
    ids, window, requests, logoutForm, context,
    history: () => JSON.parse(run('JSON.stringify(conversationHistory)')),
    async ask(text) {
      ids.userInput.value = text;
      await run('sendMessage()');
    },
    lastBubble: () => ids.messages.children.at(-1).children.at(-1),
    // The block under the newest answer: { sources, buttons, row } or null.
    lastMeta() {
      const meta = ids.messages.children.at(-1).children.at(-1).children.find(c => c.className === 'answer-meta');
      if (!meta) return null;
      const row = meta.children.find(c => c.className === 'rate');
      return {
        sources: meta.children.find(c => c.className === 'sources')?.textContent ?? null,
        row,
        buttons: row ? row.children.filter(c => c.type === 'button') : [],
      };
    },
    format: text => run(`formatMarkdown(${JSON.stringify(text)})`),
  };
}

// An HTTP 200 stream delivered as the given byte chunks.
function stream(chunks, status = 200) {
  const queue = chunks.map(c => (typeof c === 'string' ? new TextEncoder().encode(c) : c));
  return {
    status, ok: status >= 200 && status < 300,
    text: async () => Buffer.concat(queue).toString('utf8'),
    body: { getReader: () => ({
      read: async () => (queue.length ? { done: false, value: queue.shift() } : { done: true, value: undefined }),
    }) },
  };
}

const line = content => JSON.stringify({ message: { role: 'assistant', content }, done: false }) + '\n';
const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test('legacy and previous sign-in history are discarded before display', async () => {
  const old = JSON.stringify([{ role: 'user', content: 'private question' }]);
  const p = page({ local: { csubot_chat: old }, session: { csubot_chat: old, [CHAT_KEY]: old },
    sessionId: 'second-sign-in', reply: () => stream([line('ok')]) });
  assert.deepEqual(p.history(), []);
  assert.equal(p.context.localStorage.length, 0);
  assert.equal(p.context.sessionStorage.length, 0);
  await p.ask('new question');
  assert.deepEqual(p.requests[0].body.messages, [{ role: 'user', content: 'new question' }]);
});

test('a valid chat survives a reload in the same sign-in', () => {
  const mine = JSON.stringify([{ role: 'user', content: 'this tab' }]);
  const p = page({ session: { [CHAT_KEY]: mine } });
  assert.deepEqual(p.history(), JSON.parse(mine));
});

test('a reply is saved in sessionStorage only, and /chat gets the CSRF header', async () => {
  const p = page({ prefix: '/ab-sayed', reply: () => stream([line('The library '), line('is on the hill.')]) });
  await p.ask('Where is the library?');
  const sent = p.requests[0];
  assert.equal(sent.url, '/ab-sayed/chat');
  assert.equal(sent.options.headers['X-CSRF-Token'], TOKEN);
  assert.equal(sent.options.credentials, 'include');
  assert.deepEqual(sent.body.messages, [{ role: 'user', content: 'Where is the library?' }]);
  assert.deepEqual(p.history().at(-1), { role: 'assistant', content: 'The library is on the hill.' });
  assert.equal(p.context.localStorage.getItem('csubot_chat'), null);
  assert.equal(JSON.parse(p.context.sessionStorage.getItem(CHAT_KEY)).length, 2);
});

test('a reply cut at awkward places by the network is read whole', async () => {
  const answer = ['Café ', 'hours: ', '7:30 AM – 5 PM ', '🙂', ' daily.'];
  const bytes = Buffer.from(answer.map(line).join(''), 'utf8');
  for (const size of [1, 2, 3, 7, 50, bytes.length]) {
    const chunks = [];
    for (let i = 0; i < bytes.length; i += size) chunks.push(bytes.subarray(i, i + size));
    const p = page({ reply: () => stream(chunks) });
    await p.ask('hours?');
    assert.equal(p.history().at(-1).content, answer.join(''), `chunk size ${size}`);
  }
});

test('a final line with no newline still counts', async () => {
  const p = page({ reply: () => stream([line('Part one. '), line('Part two.').trimEnd()]) });
  await p.ask('q');
  assert.equal(p.history().at(-1).content, 'Part one. Part two.');
});

test('only the latest 30 messages are posted', async () => {
  const long = [];
  for (let n = 0; n < 40; n++) long.push({ role: n % 2 ? 'assistant' : 'user', content: `m${n}` });
  const p = page({ session: { [CHAT_KEY]: JSON.stringify(long) }, reply: () => stream([line('ok')]) });
  await p.ask('newest');
  const posted = p.requests[0].body.messages;
  assert.equal(posted.length, 30);
  assert.equal(posted.at(-1).content, 'newest');
  assert.equal(posted[0].content, 'm11');
  assert.equal(p.history().length, 42, 'the tab still shows the whole chat');
});

test('signed out behind the cs.csub.edu proxy (HTTP 200, status 401 in the line) goes to login', async () => {
  const p = page({ prefix: '/~ssayedmnasim/csubot',
                   reply: () => stream([JSON.stringify({ error: 'Unauthorized. Please log in.', status: 401 }) + '\n']) });
  await p.ask('q');
  assert.equal(p.context.sessionStorage.getItem(CHAT_KEY), null);
  assert.equal(p.window.location.href, '/~ssayedmnasim/csubot/login');
});

test('signed out straight from Flask (HTTP 401) goes to login', async () => {
  const p = page({ prefix: '/ab-sayed', reply: () => stream(['{"error":"Unauthorized. Please log in."}'], 401) });
  await p.ask('q');
  assert.equal(p.context.sessionStorage.getItem(CHAT_KEY), null);
  assert.equal(p.window.location.href, '/ab-sayed/login');
});

test('a busy or failed-check reply shows its message, not raw JSON', async () => {
  const busy = 'CSUBot is answering several students right now. Try again in a few seconds.';
  for (const reply of [
    () => stream([JSON.stringify({ error: busy })], 503),                          // straight from Flask
    () => stream([JSON.stringify({ error: busy, status: 503 }) + '\n'], 200),      // through the proxy
  ]) {
    const p = page({ reply });
    await p.ask('q');
    assert.ok(p.lastBubble().innerHTML.includes(busy));
    assert.ok(!p.lastBubble().innerHTML.includes('{'));
    assert.equal(p.history().at(-1).role, 'user', 'no assistant message is stored for a failure');
  }
});

test('an error line in the middle of a stream is shown', async () => {
  const p = page({ reply: () => stream([line('Starting'), '{"error": "Could not connect to AI engine."}']) });
  await p.ask('q');
  assert.ok(p.lastBubble().innerHTML.includes('Could not connect to AI engine.'));
});

test('a request_id on the first line and on error replies leaves the chat as it was', async () => {
  const id = '0b6f3c1e-8a47-4d1c-9a55-2f1d6e0c7b3a';
  const sources = [{ title: 'Library hours', file: 'library.md', updated: '2026-11-09' }];

  // First line with the sources, as /chat sends it when sections were found.
  let p = page({ reply: () => stream([JSON.stringify({ request_id: id, sources }) + '\n', line('Open 8 AM '), line('to 10 PM.')]) });
  await p.ask('library hours?');
  assert.deepEqual(p.history().at(-1), { role: 'assistant', content: 'Open 8 AM to 10 PM.', sources });
  assert.equal(p.lastMeta().sources, 'Sources: Library hours (updated Nov 9, 2026)');

  // First line with the id alone, and a fixed safety reply that carries it.
  p = page({ reply: () => stream([JSON.stringify({ request_id: id }) + '\n', line('Hello.')]) });
  await p.ask('hi');
  assert.deepEqual(p.history().at(-1), { role: 'assistant', content: 'Hello.' });
  const safety = JSON.stringify({ request_id: id, message: { role: 'assistant', content: 'Call or text 988.' }, done: true, safety: true }) + '\n';
  p = page({ reply: () => stream([safety]) });
  await p.ask('I want to kill myself');
  assert.deepEqual(p.history().at(-1), { role: 'assistant', content: 'Call or text 988.', safety: true });

  // Errors: inside the stream, and as a JSON body with an error status.
  const busy = 'CSUBot is answering several students right now. Try again in a few seconds.';
  for (const [message, reply] of [
    ['Could not connect to AI engine.', () => stream([JSON.stringify({ error: 'Could not connect to AI engine.', request_id: id }) + '\n'])],
    [busy, () => stream([JSON.stringify({ error: busy, request_id: id })], 503)],
    ['Request body too large.', () => stream([JSON.stringify({ error: 'Request body too large.', request_id: id })], 413)],
  ]) {
    p = page({ reply });
    await p.ask('q');
    assert.ok(p.lastBubble().innerHTML.includes(message), message);
    assert.ok(!p.lastBubble().innerHTML.includes('{'), 'the message is shown, not raw JSON');
    assert.equal(p.history().at(-1).role, 'user', 'no assistant message is stored for a failure');
  }
});

test('signing out clears the chat from both stores', () => {
  const p = page({ chatPage: false, session: { [CHAT_KEY]: '[{"role":"user","content":"x"}]' } });
  p.context.localStorage.setItem('csubot_chat', 'left over');
  p.logoutForm.listeners.submit();
  assert.equal(p.context.sessionStorage.getItem(CHAT_KEY), null);
  assert.equal(p.context.localStorage.getItem('csubot_chat'), null);
});

// ── Links: text from the model must never become markup ──
test('a quote in a URL cannot start a new attribute', () => {
  const p = page();
  for (const attack of [
    'See https://csub.edu/"onmouseover="alert(document.domain)"x=" for details',
    '[Registrar](https://csub.edu/"onclick="location=\'//evil.example\'"x=")',
    "[x](https://csub.edu/'onclick='alert(1))",
    '<img src=x onerror=alert(1)>',
  ]) {
    const html = p.format(attack);
    // Every tag in the output is one this page writes itself, with only its own attributes.
    for (const tag of html.match(/<[^>]*>/g) || []) {
      assert.match(tag, /^<a href="[^"]*" target="_blank" rel="noopener noreferrer">$|^<\/a>$|^<br>$/, `${attack}\n      -> ${tag}`);
    }
    assert.ok(!/<a [^>]*\bon\w+=/i.test(html), attack);
  }
});

test('ordinary links, phone numbers and emails still work', () => {
  const p = page();
  const html = p.format('Visit [CSUB website](https://www.csub.edu/registrar/?a=1&b=2). Or (https://www.csub.edu/police/), call (661) 654-3036; email registrar@csub.edu. It\'s "open".');
  assert.ok(html.includes('<a href="https://www.csub.edu/registrar/?a=1&amp;b=2" target="_blank" rel="noopener noreferrer">CSUB website</a>'));
  assert.ok(html.includes('<a href="https://www.csub.edu/police/" target="_blank"'), 'the closing ) is not part of the link');
  assert.ok(html.includes('<a href="tel:6616543036">(661) 654-3036</a>'));
  assert.ok(html.includes('<a href="mailto:registrar@csub.edu">registrar@csub.edu</a>'));
  assert.ok(html.includes('It&#39;s &quot;open&quot;.'));
});

// ── Sources and ratings under an answer ──
const SOURCES = [
  { title: 'Library hours (Fall 2026 regular schedule)', file: 'library.md', updated: '2026-11-09' },
  { title: 'What are the library hours?', file: 'faq', updated: '2026-09-10' },
  { title: 'library.md', file: 'library.md', updated: '' },
];
const sourcesLine = JSON.stringify({ sources: SOURCES }) + '\n';

test('sources are shown under the answer and kept with it', async () => {
  const p = page({ reply: () => stream([sourcesLine, line('Open 8 AM to 10 PM.')]) });
  await p.ask('library hours?');
  assert.equal(p.lastMeta().sources,
    'Sources: Library hours (Fall 2026 regular schedule) (updated Nov 9, 2026) \u00b7 Staff FAQ: What are the library hours? (updated Sep 10, 2026) \u00b7 library');
  assert.deepEqual(p.history().at(-1), { role: 'assistant', content: 'Open 8 AM to 10 PM.', sources: SOURCES });
  assert.equal(p.ids.srStatus.textContent, 'CSUBot answered: Open 8 AM to 10 PM.', 'read out once, when complete');
});

test('the sources stay on this page: only role and content go back to the server', async () => {
  const p = page({ reply: () => stream([sourcesLine, line('Open 8 AM to 10 PM.')]) });
  await p.ask('library hours?');
  await p.ask('and Saturday?');
  assert.deepEqual(p.requests[1].body.messages, [
    { role: 'user', content: 'library hours?' },
    { role: 'assistant', content: 'Open 8 AM to 10 PM.' },
    { role: 'user', content: 'and Saturday?' },
  ]);
});

test('when the bot says it does not know, the sections it looked at are not called sources', async () => {
  const p = page({ reply: () => stream([sourcesLine, line('I do not have information about the Title IX office.')]) });
  await p.ask('where is the title ix office');
  assert.equal(p.lastMeta().sources, null);
  assert.equal(p.lastMeta().buttons.length, 2, 'it can still be rated');
});

test('rating an answer posts it once, with the CSRF header, and is remembered', async () => {
  const p = page({
    prefix: '/ab-sayed',
    reply: (n, url) => (url.endsWith('/feedback') ? { ok: true, status: 200 } : stream([line('On the hill.')])),
  });
  await p.ask('Where is the library?');
  const [yes, no] = p.lastMeta().buttons;
  assert.deepEqual([yes.textContent, no.textContent], ['Yes', 'No']);
  assert.equal(no.attributes['aria-label'], 'No, this answer was not helpful');
  await no.listeners.click();
  const sent = p.requests.at(-1);
  assert.equal(sent.url, '/ab-sayed/feedback');
  assert.equal(sent.options.headers['X-CSRF-Token'], TOKEN);
  assert.deepEqual(sent.body, { helpful: false, question: 'Where is the library?', answer: 'On the hill.' });
  assert.equal(p.lastMeta().row.textContent, 'Thanks. Your rating was sent without your name.');
  assert.equal(p.history().at(-1).rated, true);

  // After a reload the rated answer does not offer the buttons again.
  const again = page({ session: { [CHAT_KEY]: p.context.sessionStorage.getItem(CHAT_KEY) } });
  assert.equal(again.lastMeta(), null);
});

test('a rating that fails says so and can be tried again after a reload', async () => {
  const p = page({ reply: (n, url) => (url.endsWith('/feedback') ? { ok: false, status: 429 } : stream([line('On the hill.')])) });
  await p.ask('Where is the library?');
  await p.lastMeta().buttons[0].listeners.click();
  assert.equal(p.lastMeta().row.textContent, 'Your rating could not be sent.');
  assert.equal(p.history().at(-1).rated, undefined);
});

test('a safety reply has no rating buttons and no sources', async () => {
  const reply = JSON.stringify({ message: { role: 'assistant', content: 'Call or text 988.' }, done: true, safety: true }) + '\n';
  const p = page({ reply: () => stream([reply]) });
  await p.ask('I want to kill myself');
  assert.equal(p.lastMeta(), null);
  assert.deepEqual(p.history().at(-1), { role: 'assistant', content: 'Call or text 988.', safety: true });
  assert.equal(p.requests.length, 1, 'nothing else is sent');
});

test('retrying after a 503 failure restores input and does not duplicate the user turn', async () => {
  let call = 0;
  const p = page({
    reply: () => (++call === 1
      ? stream([JSON.stringify({ error: 'Busy.' })], 503)
      : stream([line('Open 8 AM.')])),
  });
  await p.ask('library hours?');
  assert.equal(p.ids.userInput.value, 'library hours?', 'typed question is restored for easy retry');
  await p.ids.sendBtn.listeners.click();
  assert.deepEqual(p.requests[1].body.messages, [{ role: 'user', content: 'library hours?' }]);
  assert.deepEqual(p.history(), [
    { role: 'user', content: 'library hours?' },
    { role: 'assistant', content: 'Open 8 AM.' },
  ]);
});

test('stopping or clearing during a stream aborts cleanly without orphaned replies', async () => {
  let resolveLate;
  const p = page({
    reply: (_n, _url, options) => ({
      status: 200,
      ok: true,
      body: {
        getReader: () => ({
          read: () => new Promise((resolve, reject) => {
            const abortNow = () => {
              const err = new Error('Aborted');
              err.name = 'AbortError';
              reject(err);
            };
            if (options.signal.aborted) {
              abortNow();
              return;
            }
            resolveLate = () => resolve({ done: true, value: undefined });
            options.signal.addEventListener('abort', abortNow);
          }),
        }),
      },
    }),
  });
  const pending = p.ask('long question');
  await Promise.resolve();
  assert.equal(p.ids.stopBtn.hidden, false);
  p.ids.stopBtn.listeners.click();
  await pending;
  assert.equal(p.ids.stopBtn.hidden, true);
  assert.equal(p.ids.userInput.value, 'long question');
  assert.ok(p.lastBubble().innerHTML.includes('Stopped.'));

  // Now test Clear chat mid-stream
  const pending2 = p.ask('second question');
  await Promise.resolve();
  p.ids.clearBtn.listeners.click();
  if (resolveLate) resolveLate();
  await pending2;
  assert.deepEqual(p.history(), [], 'clearChat leaves no orphaned assistant message');
});

test('indented markdown lists and unclosed streaming <think> blocks render cleanly', () => {
  const p = page();
  const listHtml = p.format('Options:\n  *   First item\n  *   Second item');
  assert.ok(listHtml.includes('<ul><li>First item</li><li>Second item</li></ul>'), listHtml);

  const bubble = element();
  p.context.__bubble = bubble;
  vm.runInContext("renderAIContent(__bubble, 'Prefix <think>working on it')", p.context);
  assert.ok(bubble.innerHTML.includes('class="think-block"'), bubble.innerHTML);
  assert.ok(bubble.innerHTML.includes('working on it'), bubble.innerHTML);
});

let failed = 0;
for (const [name, fn] of tests) {
  try {
    await fn();
    console.log(`ok    ${name}`);
  } catch (err) {
    failed++;
    console.log(`FAIL  ${name}\n      ${String(err.message).split('\n').join('\n      ')}`);
  }
}
console.log(`\n${tests.length - failed} of ${tests.length} passed`);
process.exit(failed ? 1 : 0);
