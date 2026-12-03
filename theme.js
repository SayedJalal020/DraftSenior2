(function () {
  const storageKey = 'csubot_theme';
  const root = document.documentElement;
  let preference;
  try {
    preference = localStorage.getItem(storageKey);
  } catch { /* Storage may be disabled. */ }

  // This script runs in the head before the first stylesheet.
  const systemDark = !preference && window.matchMedia?.('(prefers-color-scheme: dark)').matches;
  root.dataset.theme = preference === 'dark' || systemDark ? 'dark' : 'light';

  document.addEventListener('DOMContentLoaded', () => {
    const toggles = document.querySelectorAll('[data-theme-toggle]');

    function updateButtons() {
      const dark = root.dataset.theme === 'dark';
      for (const button of toggles) {
        button.setAttribute('aria-pressed', String(dark));
        button.setAttribute('aria-label', dark ? 'Switch to light mode' : 'Switch to dark mode');
        const label = button.querySelector('.theme-label');
        if (label) label.textContent = dark ? 'Light' : 'Dark';
      }
    }

    updateButtons();
    for (const button of toggles) {
      button.addEventListener('click', () => {
        const next = root.dataset.theme === 'dark' ? 'light' : 'dark';
        root.dataset.theme = next;
        try { localStorage.setItem(storageKey, next); } catch { /* Keep the choice on this page. */ }
        updateButtons();
      });
    }
  });
})();
