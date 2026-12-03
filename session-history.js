// All pages share logout cleanup. Only the current sign-in can restore a chat.
(function () {
  const sessionId = document.currentScript.dataset.session;
  const prefix = 'csubot_chat:';
  const key = prefix + sessionId;
  let active = Boolean(sessionId);

  function purge(keepKey) {
    try {
      localStorage.removeItem('csubot_chat');
    } catch { /* Storage may be disabled. */ }
    try {
      sessionStorage.removeItem('csubot_chat');
      for (let i = sessionStorage.length - 1; i >= 0; i--) {
        const name = sessionStorage.key(i);
        if (name && name.startsWith(prefix) && name !== keepKey) sessionStorage.removeItem(name);
      }
    } catch { /* Storage may be disabled. */ }
  }

  function end() {
    active = false;
    purge(null);
  }

  purge(active ? key : null);
  document.querySelector('form[action$="/logout"]')?.addEventListener('submit', end);
  window.addEventListener('pageshow', event => {
    if (event.persisted) window.location.reload();
  });

  window.csubotChatSession = {
    end,
    load() {
      if (!active) return [];
      try {
        const messages = JSON.parse(sessionStorage.getItem(key));
        if (Array.isArray(messages)) return messages;
      } catch { /* Missing or invalid history starts an empty conversation. */ }
      return [];
    },
    save(messages) {
      if (!active) return;
      try {
        sessionStorage.setItem(key, JSON.stringify(messages));
      } catch { /* Storage may be disabled or full. */ }
    },
  };
})();
