(function () {
  'use strict';

  const body = document.body;

  // ------------------------------------------------------------------------
  // 1. Inline-Hinweiszeile (Artikel) & Such-Hint (Portal)
  // ------------------------------------------------------------------------
  const notice = document.getElementById('inline-notice');
  const noticeText = document.getElementById('inline-notice-text');
  const noticeClose = document.getElementById('inline-notice-close');
  const searchHint = document.getElementById('search-hint');

  function clearEl(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function appendResults(target, msg, links) {
    clearEl(target);
    target.appendChild(document.createTextNode(msg));
    if (links && links.length) {
      links.forEach((item, idx) => {
        if (idx > 0) target.appendChild(document.createTextNode(', '));
        const a = document.createElement('a');
        a.href = item.url;
        a.textContent = item.title;
        target.appendChild(a);
      });
    }
  }

  function showNotice(msg, links) {
    if (notice && noticeText) {
      appendResults(noticeText, msg, links);
      notice.classList.add('visible');
    } else if (searchHint) {
      appendResults(searchHint, msg, links);
    }
  }

  if (noticeClose && notice) {
    noticeClose.addEventListener('click', () => {
      notice.classList.remove('visible');
    });
  }

  // Event-Delegation 
  document.addEventListener('click', (e) => {
    const el = e.target.closest('.js-dummy-action');
    if (!el) return;
    e.preventDefault();
    showNotice(el.getAttribute('data-message') || 'Diese Funktion ist in der statischen Ausgabe deaktiviert.');
  });


  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '0';
    ta.style.left = '0';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    if (!ok) throw new Error('execCommand fehlgeschlagen');
  }

  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('.wp-code-copy');
    if (!btn) return;
    e.preventDefault();
    const box = btn.closest('.wp-code');
    const code = box?.querySelector('td.lntd:last-child pre code')
      ?? box?.querySelector('pre code')
      ?? box?.querySelector('pre');
    if (!code) {
      console.warn('wp-code-copy: kein Code-Element gefunden', box);
      return;
    }
    try {
      await copyText(code.textContent);
      btn.classList.add('is-copied');
      btn.setAttribute('aria-label', 'Kopiert');
      clearTimeout(btn._copyTimer);
      btn._copyTimer = setTimeout(() => {
        btn.classList.remove('is-copied');
        btn.setAttribute('aria-label', 'Code kopieren');
      }, 1400);
    } catch (err) {
      console.error('Kopieren fehlgeschlagen:', err);
      btn.setAttribute('title', 'Kopieren fehlgeschlagen');
    }
  });

  // ------------------------------------------------------------------------
  // 2. Suchindex (/index.json) laden + Suche + "Zufaelliger Bloedsinn"
  // ------------------------------------------------------------------------
  const indexUrl = body.getAttribute('data-search-index') || '/index.json';
  let indexPromise = null;

  function loadIndex() {
    if (indexPromise) return indexPromise;
    indexPromise = fetch(indexUrl)
      .then((res) => {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .catch(() => []);
    return indexPromise;
  }

  function getPortalLinks() {
    return Array.from(document.querySelectorAll('.site-link')).map((a) => {
      const titleEl = a.querySelector('.site-title');
      return {
        title: titleEl ? titleEl.textContent.trim() : '',
        url: a.href,
        description: '',
        categories: []
      };
    }).filter((item) => item.title);
  }

  const datalist = document.getElementById('wurstlpedia-entries');
  if (datalist) {
    loadIndex().then((articles) => {
      const seen = new Set(Array.from(datalist.options).map((o) => o.value));
      articles.forEach((item) => {
        if (!seen.has(item.title)) {
          const opt = document.createElement('option');
          opt.value = item.title;
          datalist.appendChild(opt);
          seen.add(item.title);
        }
      });
    });
  }

  const searchForm = document.getElementById('search-form');
  const searchInput = document.getElementById('search-input');

  if (searchForm && searchInput) {
    searchForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const query = searchInput.value.trim();
      if (!query) {
        showNotice('Bitte gib einen Suchbegriff ein – z. B. Hohlwelt, Artemis oder Einheitskennzeichnung.');
        return;
      }

      const lower = query.toLowerCase();
      const articles = await loadIndex();
      const combined = articles.concat(getPortalLinks());

      const exact = combined.find((item) => item.title.toLowerCase() === lower);
      if (exact) {
        window.location.href = exact.url;
        return;
      }

      const matches = combined.filter((item) => {
        const hay = [
          item.title,
          item.description || '',
          (item.categories || []).join(' ')
        ].join(' ').toLowerCase();
        return hay.includes(lower);
      });

      if (matches.length === 1) {
        window.location.href = matches[0].url;
      } else if (matches.length > 1) {
        showNotice(`Treffer für „${query}“: `, matches);
      } else {
        showNotice(`Kein Eintrag für „${query}“ gefunden.`);
      }
    });
  }

  document.querySelectorAll('.js-random-article').forEach((link) => {
    link.addEventListener('click', async (e) => {
      e.preventDefault();
      const articles = await loadIndex();
      if (!articles.length) {
        showNotice('Noch keine Artikel im Suchindex gefunden.');
        return;
      }
      const currentPath = window.location.pathname;
      const candidates = articles.filter((a) => {
        try {
          return new URL(a.url, window.location.origin).pathname !== currentPath;
        } catch (_) {
          return true;
        }
      });
      const pool = candidates.length ? candidates : articles;
      const pick = pool[Math.floor(Math.random() * pool.length)];
      window.location.href = pick.url;
    });
  });

  // ------------------------------------------------------------------------
  // 3. Native <dialog> Lightbox fuer {{< figure >}} Rasterbilder
  // ------------------------------------------------------------------------
  const lightbox = document.getElementById('lightbox');
  const lightboxImg = document.getElementById('lightbox-img');
  const lightboxCaption = document.getElementById('lightbox-caption');

  if (lightbox && lightboxImg && lightboxCaption) {
    document.querySelectorAll('.thumb-tright a').forEach((link) => {
      const thumb = link.querySelector('img');
      if (!thumb) return;

      link.addEventListener('click', (event) => {
        event.preventDefault();
        const rawHref = link.getAttribute('href');
        lightboxImg.src = rawHref && rawHref !== '#' ? link.href : (thumb.currentSrc || thumb.src);
        lightboxImg.alt = thumb.alt || '';
        const caption = link
          .closest('.thumb-tright')
          ?.querySelector('figcaption, .thumbcaption')
          ?.textContent.trim();
        lightboxCaption.textContent = caption || thumb.alt || '';
        lightbox.showModal();
      });
    });

    const closeBtn = lightbox.querySelector('.lightbox-close');
    if (closeBtn) {
      closeBtn.addEventListener('click', () => lightbox.close());
    }
    lightbox.addEventListener('click', (event) => {
      if (event.target === lightbox) lightbox.close();
    });
  }
})();
