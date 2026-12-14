(() => {
  const toggle = document.querySelector('[data-nav-toggle]');
  const close = () => {
    document.body.classList.remove('nav-open');
    toggle?.setAttribute('aria-expanded', 'false');
  };
  toggle?.addEventListener('click', () => {
    const open = document.body.classList.toggle('nav-open');
    toggle.setAttribute('aria-expanded', String(open));
  });
  document.querySelector('[data-nav-close]')?.addEventListener('click', close);
  document.addEventListener('keydown', event => { if (event.key === 'Escape') close(); });
  document.querySelectorAll('[data-dismiss-alert]').forEach(button => button.addEventListener('click', () => button.closest('.alert')?.remove()));
  document.querySelectorAll('form[data-confirm]').forEach(form => form.addEventListener('submit', event => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  }));

  document.querySelectorAll('form').forEach(form => {
    form.addEventListener('submit', event => {
      if (event.defaultPrevented) return;
      const method = (form.getAttribute('method') || 'get').toLowerCase();
      if (method !== 'post') return;
      if (form.dataset.submitting === 'true') {
        event.preventDefault();
        return;
      }
      form.dataset.submitting = 'true';
      form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach(button => {
        button.disabled = true;
      });
    });
  });

  window.addEventListener('pageshow', event => {
    if (event.persisted) {
      document.querySelectorAll('form[data-submitting="true"]').forEach(form => {
        delete form.dataset.submitting;
        form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach(button => {
          button.disabled = false;
        });
      });
    }
  });
})();
