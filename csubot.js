const PREFIX = window.CSUBOT_PREFIX || '';
const API_URL = PREFIX + '/chat';
const FEEDBACK_URL = PREFIX + '/feedback';
const CSRF_TOKEN = document.querySelector('meta[name="csrf-token"]')?.content || '';
const MAX_MESSAGES_SENT = 30;

const messagesEl = document.getElementById('messages');
const inputEl = document.getElementById('userInput');
const sendBtn = document.getElementById('sendBtn');
const stopBtn = document.getElementById('stopBtn');
const clearBtn = document.getElementById('clearBtn');
const emptyState = document.getElementById('emptyState');
const errorToast = document.getElementById('errorToast');
const srStatus = document.getElementById('srStatus');

// Keep in sync with NO_ANSWER_RE in rag.py.
const NO_ANSWER_RE = new RegExp(
  "\\b(do not|don't|don\u2019t|does not|doesn't) have (that |any |the |this |specific |enough )*information"
  + "|\\b(context|information) (provided )?(does not|doesn't) (contain|include|list|mention|cover)"
  + "|^\\s*(I cannot|I can't|I can\u2019t|I am unable to|I am not able to|no puedo)\\b"
  + "|\\bno tengo (esa |esta |la |ninguna )?informaci[o\u00f3]n",
  'i'
);
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

let conversationHistory = [];
let isGenerating = false;
let activeAbort = null;
let generationSeq = 0;

function saveChat() {
  window.csubotChatSession.save(conversationHistory);
}

function restoreChat() {
  conversationHistory = window.csubotChatSession.load();
  if (!conversationHistory.length) return;

  emptyState.style.display = 'none';
  let question = '';
  for (const msg of conversationHistory) {
    if (msg.role === 'user') {
      addMessage('user', msg.content);
      question = msg.content;
    } else if (msg.role === 'assistant') {
      addAnswerMeta(addMessage('ai', msg.content), msg, question);
    }
  }
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

clearBtn?.addEventListener('click', clearChat);
sendBtn?.addEventListener('click', sendMessage);
stopBtn?.addEventListener('click', stopGenerating);

inputEl.addEventListener('input', () => {
  inputEl.style.height = 'auto';
  inputEl.style.height = Math.min(inputEl.scrollHeight, 140) + 'px';
});

inputEl.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    if (!isGenerating) sendMessage();
  }
});

function showError(msg) {
  errorToast.textContent = msg;
  errorToast.style.display = 'block';
  setTimeout(() => { errorToast.style.display = 'none'; }, 5000);
}

function stopGenerating() {
  if (activeAbort) activeAbort.abort();
}

function clearChat() {
  generationSeq++;
  if (activeAbort) {
    activeAbort.abort();
    activeAbort = null;
  }
  isGenerating = false;
  sendBtn.disabled = false;
  if (stopBtn) stopBtn.hidden = true;
  conversationHistory = [];
  saveChat();
  messagesEl.innerHTML = '';
  messagesEl.children = [];
  messagesEl.appendChild(emptyState);
  emptyState.style.display = 'block';
}

function announce(text) {
  if (srStatus) srStatus.textContent = text;
}

function plainText(markdown) {
  return markdown
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '$1')
    .replace(/\*+/g, '');
}

function formatDay(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || '');
  return m ? `${MONTHS[Number(m[2]) - 1]} ${Number(m[3])}, ${m[1]}` : '';
}

function sourceLabel(src) {
  let name = String(src.title || '');
  if (src.file === 'faq') name = 'Staff FAQ: ' + name;
  else if (name === src.file) name = name.replace(/\.md$/, '');
  const day = formatDay(src.updated);
  return day ? `${name} (updated ${day})` : name;
}

function addAnswerMeta(bubble, entry, question) {
  const sources = Array.isArray(entry.sources) ? entry.sources : [];
  const showSources = sources.length > 0 && !NO_ANSWER_RE.test(entry.content);
  const canRate = Boolean(question) && !entry.safety && !entry.unethical && !entry.rated;
  if (!showSources && !canRate) return;

  const meta = document.createElement('div');
  meta.className = 'answer-meta';
  if (showSources) {
    const line = document.createElement('div');
    line.className = 'sources';
    line.textContent = 'Sources: ' + sources.map(sourceLabel).join(' \u00b7 ');
    meta.appendChild(line);
  }
  if (canRate) {
    const row = document.createElement('div');
    row.className = 'rate';
    const ask = document.createElement('span');
    ask.textContent = 'Was this helpful?';
    row.appendChild(ask);
    for (const helpful of [true, false]) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.textContent = helpful ? 'Yes' : 'No';
      btn.setAttribute('aria-label', helpful ? 'Yes, this answer was helpful' : 'No, this answer was not helpful');
      btn.addEventListener('click', () => sendFeedback(row, entry, question, helpful));
      row.appendChild(btn);
    }
    meta.appendChild(row);
  }
  bubble.appendChild(meta);
}

async function sendFeedback(row, entry, question, helpful) {
  row.textContent = 'Sending\u2026';
  try {
    const res = await fetch(FEEDBACK_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF_TOKEN },
      credentials: 'include',
      body: JSON.stringify({ helpful, question, answer: entry.content }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    entry.rated = true;
    saveChat();
    row.textContent = 'Thanks. Your rating was sent without your name.';
  } catch (err) {
    console.error(err);
    row.textContent = 'Your rating could not be sent.';
  }
  announce(row.textContent);
}

function addMessage(role, content) {
  emptyState.style.display = 'none';

  const wrapper = document.createElement('div');
  wrapper.className = `message ${role}`;

  const avatar = document.createElement('div');
  avatar.className = 'avatar';
  avatar.textContent = role === 'user' ? 'You' : 'AI';

  const bubble = document.createElement('div');
  bubble.className = 'bubble';

  if (role === 'ai') {
    if (content) {
      renderAIContent(bubble, content);
    } else {
      bubble.innerHTML = '<div class="typing-indicator" aria-hidden="true"><span></span><span></span><span></span></div>';
    }
  } else {
    bubble.textContent = content;
  }

  wrapper.appendChild(avatar);
  wrapper.appendChild(bubble);
  messagesEl.appendChild(wrapper);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return bubble;
}

function renderAIContent(bubble, text) {
  const thinkRe = /<think>([\s\S]*?)<\/think>/g;
  let html = '';
  let lastIdx = 0;
  let match;

  while ((match = thinkRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      html += formatMarkdown(text.slice(lastIdx, match.index));
    }
    html += `<div class="think-block"><span class="think-label">thinking</span>${escapeHtml(match[1].trim())}</div>`;
    lastIdx = thinkRe.lastIndex;
  }

  const rest = text.slice(lastIdx);
  const openIdx = rest.indexOf('<think>');
  if (openIdx !== -1) {
    if (openIdx > 0) html += formatMarkdown(rest.slice(0, openIdx));
    html += `<div class="think-block"><span class="think-label">thinking</span>${escapeHtml(rest.slice(openIdx + 7).trim())}</div>`;
  } else if (rest) {
    html += formatMarkdown(rest);
  }
  bubble.innerHTML = html || '&nbsp;';
}

// Operates on HTML-escaped text; URLs stop before escaped quotes/brackets so
// model output can never break out of href="..." to inject attributes.
const URL_CHAR = '(?:(?!&quot;|&#39;|&lt;|&gt;)[^\\s<])';
const MD_LINK_RE = new RegExp(`\\[([^\\]]+)\\]\\((https?:\\/\\/(?:(?!\\))${URL_CHAR})+)\\)`, 'gi');
const BARE_URL_RE = new RegExp(`(https?:\\/\\/${URL_CHAR}+)`, 'gi');

function formatMarkdown(text) {
  let s = escapeHtml(text);

  s = s.replace(MD_LINK_RE, (_, label, url) => {
    const shown = label === url ? url : label;
    return `<a href="${url}" target="_blank" rel="noopener noreferrer">${shown}</a>`;
  });

  s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');

  let insideLink = false;
  s = s.split(/(<[^>]+>)/).map(part => {
    if (part.startsWith('<')) {
      if (/^<a\b/i.test(part)) insideLink = true;
      if (/^<\/a>/i.test(part)) insideLink = false;
      return part;
    }
    if (insideLink) return part;
    part = part.replace(BARE_URL_RE, raw => {
      let url = raw;
      while ((/[.,;:]$/.test(url) && !/&amp;$/.test(url)) || (url.endsWith(')') && !url.includes('('))) {
        url = url.slice(0, -1);
      }
      const tail = raw.slice(url.length);
      return `<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>${tail}`;
    });
    part = part.replace(
      /[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}/g,
      email => `<a href="mailto:${email}">${email}</a>`
    );
    part = part.replace(
      /\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}/g,
      phone => `<a href="tel:${phone.replace(/[^\d+]/g, '')}">${phone}</a>`
    );
    return part;
  }).join('');

  const out = [];
  let list = null;
  const closeList = () => {
    if (!list) return;
    out.push(list === 'ul' ? '</ul>' : '</ol>');
    list = null;
  };

  for (const line of s.split('\n')) {
    const ul = line.match(/^\s*[-*]\s+(.+)$/);
    const ol = line.match(/^\s*\d+\.\s+(.+)$/);
    if (ul) {
      if (list !== 'ul') {
        closeList();
        out.push('<ul>');
        list = 'ul';
      }
      out.push(`<li>${ul[1]}</li>`);
    } else if (ol) {
      if (list !== 'ol') {
        closeList();
        out.push('<ol>');
        list = 'ol';
      }
      out.push(`<li>${ol[1]}</li>`);
    } else {
      closeList();
      out.push(line === '' ? '<br>' : `${line}<br>`);
    }
  }
  closeList();
  return out.join('').replace(/(<br>)+$/g, '');
}

function escapeHtml(str) {
  return str
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function saveAssistantReply(reply, sources, safety, unethical) {
  const entry = { role: 'assistant', content: reply };
  if (sources && sources.length) entry.sources = sources;
  if (safety) entry.safety = true;
  if (unethical) entry.unethical = true;
  conversationHistory.push(entry);
  saveChat();
  return entry;
}

async function sendMessage() {
  const text = inputEl.value.trim();
  if (!text || isGenerating) return;

  if (conversationHistory.length && conversationHistory[conversationHistory.length - 1].role === 'user') {
    conversationHistory.pop();
  }
  conversationHistory.push({ role: 'user', content: text });
  saveChat();
  addMessage('user', text);

  inputEl.value = '';
  inputEl.style.height = 'auto';
  isGenerating = true;
  sendBtn.disabled = true;
  if (stopBtn) stopBtn.hidden = false;

  const seq = ++generationSeq;
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  activeAbort = controller;

  const aiBubble = addMessage('ai', '');
  let reply = '';
  let sources = null;
  let safety = false;
  let unethical = false;
  announce('CSUBot is answering.');

  try {
    const opts = {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF_TOKEN },
      credentials: 'include',
      body: JSON.stringify({
        messages: conversationHistory.slice(-MAX_MESSAGES_SENT)
          .map(m => ({ role: m.role, content: m.content })),
      }),
    };
    if (controller) opts.signal = controller.signal;

    const res = await fetch(API_URL, opts);
    if (seq !== generationSeq) return;

    if (res.status === 401) {
      window.csubotChatSession.end();
      window.location.href = PREFIX + '/login';
      return;
    }
    if (res.status === 429) {
      throw new Error('Rate limit reached. Please wait before sending more messages.');
    }
    if (!res.ok) {
      const raw = await res.text();
      let detail = raw;
      try { detail = JSON.parse(raw).error || raw; } catch { /* plain text */ }
      throw new Error(detail || `Server error ${res.status}`);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let pending = '';

    while (true) {
      const { done, value } = await reader.read();
      if (seq !== generationSeq) return;
      pending += decoder.decode(value || new Uint8Array(), { stream: !done });
      const lines = pending.split('\n');
      pending = done ? '' : lines.pop();

      for (const line of lines) {
        if (!line.trim()) continue;
        let msg;
        try {
          msg = JSON.parse(line);
        } catch {
          continue;
        }
        // Through Odin proxy, upstream HTTP errors arrive as {"error", "status"} inside HTTP 200.
        if (msg.status === 401) {
          window.csubotChatSession.end();
          window.location.href = PREFIX + '/login';
          return;
        }
        if (msg.error) throw new Error(msg.error);
        if (Array.isArray(msg.sources)) sources = msg.sources;
        if (msg.safety) safety = true;
        if (msg.unethical) unethical = true;
        if (msg.message?.content) {
          reply += msg.message.content;
          renderAIContent(aiBubble, reply);
          messagesEl.scrollTop = messagesEl.scrollHeight;
        }
      }
      if (done) break;
    }

    if (!reply) throw new Error('The model returned an empty response.');

    const entry = saveAssistantReply(reply, sources, safety, unethical);
    addAnswerMeta(aiBubble, entry, text);
    announce('CSUBot answered: ' + plainText(reply));
  } catch (err) {
    if (seq !== generationSeq) return;
    if (err && err.name === 'AbortError') {
      if (reply) {
        saveAssistantReply(reply, sources, false, false);
      } else {
        aiBubble.innerHTML = '<span class="stream-stopped">Stopped.</span>';
        if (!inputEl.value) inputEl.value = text;
      }
      announce('Answer stopped.');
      return;
    }
    console.error(err);
    if (!inputEl.value) inputEl.value = text;
    aiBubble.innerHTML = `<span class="stream-error">⚠️ ${escapeHtml(err.message)}</span>`;
    showError(err.message);
  } finally {
    if (seq === generationSeq) {
      activeAbort = null;
      isGenerating = false;
      sendBtn.disabled = false;
      if (stopBtn) stopBtn.hidden = true;
      inputEl.focus();
    }
  }
}

restoreChat();
