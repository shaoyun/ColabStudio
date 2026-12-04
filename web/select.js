(() => {
  if (typeof window === 'undefined' || !window.customElements) return;

  const CHIP_SVG = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="2.5"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/></svg>';
  const CHEVRON_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';
  const CHECK_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>';

  let openInstance = null;
  let globalListenersReady = false;
  let uidCounter = 0;

  function ensureGlobalListeners() {
    if (globalListenersReady) return;
    globalListenersReady = true;

    document.addEventListener('pointerdown', (ev) => {
      if (!openInstance) return;
      const t = ev.target;
      if (openInstance.contains(t) || (openInstance._menu && openInstance._menu.contains(t))) return;
      openInstance.close(false);
    }, true);

    document.addEventListener('scroll', (ev) => {
      if (!openInstance) return;
      const t = ev.target;
      if (openInstance._menu && (t === openInstance._menu || (t instanceof Node && openInstance._menu.contains(t)))) return;
      openInstance.close(false);
    }, true);

    window.addEventListener('resize', () => {
      if (openInstance) openInstance.close(false);
    });

    document.addEventListener('keydown', (ev) => {
      if (!openInstance) return;
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        openInstance.close(true);
      } else if (ev.key === 'Tab') {
        openInstance.close(false);
      }
    }, true);

    document.addEventListener('click', (ev) => {
      const lbl = ev.target instanceof Element ? ev.target.closest('label[for]') : null;
      if (!lbl) return;
      const targetId = lbl.getAttribute('for');
      if (!targetId) return;
      const target = document.getElementById(targetId);
      if (target && target.tagName === 'CS-SELECT') {
        ev.preventDefault();
        if (!target.disabled) {
          target.focus();
          target.toggle();
        }
      }
    });
  }

  class StudioOption extends HTMLElement {
    get value() {
      return this.hasAttribute('value') ? this.getAttribute('value') : this.textContent.trim();
    }
    set value(v) {
      this.setAttribute('value', v == null ? '' : String(v));
    }
    get disabled() {
      return this.hasAttribute('disabled');
    }
    set disabled(flag) {
      if (flag) this.setAttribute('disabled', '');
      else this.removeAttribute('disabled');
    }
    get selected() {
      return this.hasAttribute('selected');
    }
    set selected(flag) {
      if (flag) this.setAttribute('selected', '');
      else this.removeAttribute('selected');
    }
  }

  class StudioSelect extends HTMLElement {
    static get observedAttributes() {
      return ['disabled', 'data-icon', 'data-size', 'aria-label'];
    }

    constructor() {
      super();
      this._value = null;
      this._open = false;
      this._activeIdx = -1;
      this._onchange = null;
      this._trigger = null;
      this._iconEl = null;
      this._labelEl = null;
      this._menu = null;
      this._observer = null;
      this._mutating = false;
      this._uid = ++uidCounter;
    }

    connectedCallback() {
      ensureGlobalListeners();
      this._ensureTrigger();
      this._syncFromChildren();
      this._syncTrigger();
      this._ensureObserver();
    }

    disconnectedCallback() {
      if (this._observer) {
        this._observer.disconnect();
      }
      this.close(false);
    }

    attributeChangedCallback(name) {
      if (!this._trigger) return;
      if (name === 'disabled') {
        if (this.disabled && this._open) this.close(false);
        this._syncTrigger();
      } else if (name === 'data-icon') {
        this._syncIcon();
      } else if (name === 'aria-label') {
        const lbl = this.getAttribute('aria-label');
        if (lbl) this._trigger.setAttribute('aria-label', lbl);
        else this._trigger.removeAttribute('aria-label');
      }
    }

    _ensureTrigger() {
      if (this._trigger) return;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'cs-select-trigger';
      btn.setAttribute('role', 'combobox');
      btn.setAttribute('aria-haspopup', 'listbox');
      btn.setAttribute('aria-expanded', 'false');
      const ariaLbl = this.getAttribute('aria-label');
      if (ariaLbl) btn.setAttribute('aria-label', ariaLbl);

      const iconSpan = document.createElement('span');
      iconSpan.className = 'cs-select-icon';
      iconSpan.hidden = true;

      const labelSpan = document.createElement('span');
      labelSpan.className = 'cs-select-label';

      const arrowSpan = document.createElement('span');
      arrowSpan.className = 'cs-select-chevron';
      arrowSpan.innerHTML = CHEVRON_SVG;

      btn.append(iconSpan, labelSpan, arrowSpan);
      this.prepend(btn);

      this._trigger = btn;
      this._iconEl = iconSpan;
      this._labelEl = labelSpan;
      this._syncIcon();

      btn.addEventListener('click', (ev) => {
        ev.preventDefault();
        if (this.disabled) return;
        this.toggle();
      });

      btn.addEventListener('keydown', (ev) => {
        if (this.disabled) return;
        if (!this._open) {
          if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp' || ev.key === 'Enter' || ev.key === ' ') {
            ev.preventDefault();
            this.open(ev.key === 'ArrowUp' ? -1 : 1);
          }
          return;
        }
        if (ev.key === 'ArrowDown') {
          ev.preventDefault();
          this._moveActive(1);
        } else if (ev.key === 'ArrowUp') {
          ev.preventDefault();
          this._moveActive(-1);
        } else if (ev.key === 'Home') {
          ev.preventDefault();
          this._moveEdge(1);
        } else if (ev.key === 'End') {
          ev.preventDefault();
          this._moveEdge(-1);
        } else if (ev.key === 'Enter' || ev.key === ' ') {
          ev.preventDefault();
          this._commitActive();
        }
      });
    }

    _syncIcon() {
      if (!this._iconEl) return;
      const iconKind = this.getAttribute('data-icon');
      if (iconKind === 'chip') {
        this._iconEl.innerHTML = CHIP_SVG;
        this._iconEl.hidden = false;
      } else {
        this._iconEl.innerHTML = '';
        this._iconEl.hidden = true;
      }
    }

    _ensureObserver() {
      if (this._observer) return;
      const isOptionMutation = (rec) => {
        const t = rec.target;
        if (this._trigger && (t === this._trigger || this._trigger.contains(t))) {
          return false;
        }
        if (rec.type === 'childList') {
          for (const n of rec.addedNodes) {
            if (n && n.nodeName === 'CS-OPTION') return true;
          }
          for (const n of rec.removedNodes) {
            if (n && n.nodeName === 'CS-OPTION') return true;
          }
          return false;
        }
        if (t === this) return false;
        if (t && t.nodeName === 'CS-OPTION') return true;
        if (t && t.parentElement && t.parentElement.nodeName === 'CS-OPTION') return true;
        return false;
      };
      this._observer = new MutationObserver((records) => {
        if (this._mutating) return;
        if (!records.some(isOptionMutation)) return;
        this._syncFromChildren();
        this._syncTrigger();
        if (this._open) this._renderMenu();
      });
      this._observer.observe(this, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ['value', 'disabled', 'selected', 'data-title', 'data-sub'],
        characterData: true,
      });
    }

    _syncFromChildren() {
      const opts = this.options;
      if (!opts.length) {
        this._value = '';
        return;
      }
      if (this._value !== null && opts.some((o) => o.value === this._value)) {
        return;
      }
      const selOpt = opts.find((o) => o.hasAttribute('selected')) || opts[0];
      this._value = selOpt ? selOpt.value : '';
    }

    get options() {
      return Array.from(this.children).filter((el) => el.tagName === 'CS-OPTION');
    }

    get value() {
      const opts = this.options;
      if (this._value !== null && opts.some((o) => o.value === this._value)) {
        return this._value;
      }
      const selOpt = opts.find((o) => o.hasAttribute('selected')) || opts[0];
      return selOpt ? selOpt.value : '';
    }

    set value(v) {
      const next = v == null ? '' : String(v);
      this._value = next;
      this._mutating = true;
      try {
        for (const opt of this.options) {
          if (opt.value === next) opt.setAttribute('selected', '');
          else opt.removeAttribute('selected');
        }
      } finally {
        if (this._observer) this._observer.takeRecords();
        this._mutating = false;
      }
      this._syncTrigger();
      if (this._open) this._renderMenu();
    }

    get disabled() {
      return this.hasAttribute('disabled');
    }

    set disabled(flag) {
      if (flag) {
        this.setAttribute('disabled', '');
        if (this._open) this.close(false);
      } else {
        this.removeAttribute('disabled');
      }
      this._syncTrigger();
    }

    get onchange() {
      return this._onchange;
    }

    set onchange(fn) {
      if (this._onchange) {
        this.removeEventListener('change', this._onchange);
      }
      this._onchange = typeof fn === 'function' ? fn : null;
      if (this._onchange) {
        this.addEventListener('change', this._onchange);
      }
    }

    focus() {
      this._ensureTrigger();
      this._trigger.focus();
    }

    setOptions(items) {
      this._ensureTrigger();
      const prev = this.value;
      const list = Array.isArray(items) ? items : [];
      this._mutating = true;
      try {
        for (const child of Array.from(this.children)) {
          if (child !== this._trigger) child.remove();
        }
        const frag = document.createDocumentFragment();
        for (const item of list) {
          const opt = document.createElement('cs-option');
          const val = item && item.value != null ? String(item.value) : '';
          opt.setAttribute('value', val);
          opt.textContent = item && item.label != null ? String(item.label) : val;
          if (item && item.title != null) opt.dataset.title = String(item.title);
          if (item && item.sub != null) opt.dataset.sub = String(item.sub);
          if (item && item.disabled) opt.setAttribute('disabled', '');
          frag.append(opt);
        }
        this.append(frag);
        const opts = this.options;
        const target = opts.some((o) => o.value === prev) ? prev : (opts[0] ? opts[0].value : '');
        this._value = target;
        for (const opt of opts) {
          if (opt.value === target) opt.setAttribute('selected', '');
          else opt.removeAttribute('selected');
        }
      } finally {
        if (this._observer) this._observer.takeRecords();
        this._mutating = false;
      }
      this._syncTrigger();
      if (this._open) {
        this._renderMenu();
        this._positionMenu();
      }
    }

    addOption(value, label, extra = {}) {
      this._ensureTrigger();
      const s = value == null ? '' : String(value);
      if (this.options.some((o) => o.value === s)) return;
      this._mutating = true;
      try {
        const opt = document.createElement('cs-option');
        opt.setAttribute('value', s);
        opt.textContent = label != null ? String(label) : s;
        if (extra.title != null) opt.dataset.title = String(extra.title);
        if (extra.sub != null) opt.dataset.sub = String(extra.sub);
        if (extra.disabled) opt.setAttribute('disabled', '');
        this.append(opt);
      } finally {
        if (this._observer) this._observer.takeRecords();
        this._mutating = false;
      }
      this._syncTrigger();
      if (this._open) {
        this._renderMenu();
        this._positionMenu();
      }
    }

    _syncTrigger() {
      if (!this._trigger) return;
      const opts = this.options;
      const curVal = this.value;
      const curOpt = opts.find((o) => o.value === curVal) || opts[0];
      const text = curOpt ? (curOpt.dataset.trigger || curOpt.textContent.trim()) : '请选择';
      const titleText = curOpt ? curOpt.textContent.trim() : '';
      const isDisabled = this.disabled;
      const expanded = this._open ? 'true' : 'false';
      if (this._labelEl.textContent !== text) {
        this._labelEl.textContent = text;
      }
      if (this._trigger.title !== titleText) {
        this._trigger.title = titleText;
      }
      if (this._trigger.disabled !== isDisabled) {
        this._trigger.disabled = isDisabled;
      }
      if (this._trigger.getAttribute('aria-expanded') !== expanded) {
        this._trigger.setAttribute('aria-expanded', expanded);
      }
    }

    toggle() {
      if (this._open) this.close(false);
      else this.open(0);
    }

    open(dirHint = 0) {
      if (this.disabled || this._open) return;
      this._ensureTrigger();
      if (openInstance && openInstance !== this) {
        openInstance.close(false);
      }
      if (!this.options.length) return;

      this._open = true;
      openInstance = this;
      this.setAttribute('data-open', 'true');
      this._trigger.setAttribute('aria-expanded', 'true');

      if (!this._menu) {
        const menu = document.createElement('div');
        menu.className = 'cs-select-menu';
        menu.id = `cs-select-menu-${this._uid}`;
        menu.setAttribute('role', 'listbox');
        menu.addEventListener('mousedown', (ev) => {
          // Keep keyboard focus on trigger while allowing option clicks.
          ev.preventDefault();
        });
        this._menu = menu;
      }

      const opts = this.options;
      const curVal = this.value;
      let idx = opts.findIndex((o) => o.value === curVal && !o.disabled);
      if (idx < 0) idx = opts.findIndex((o) => !o.disabled);
      this._activeIdx = idx;

      this._renderMenu();
      if (!this._menu.parentNode) {
        document.body.append(this._menu);
      }
      this._trigger.setAttribute('aria-controls', this._menu.id);
      this._positionMenu();
      if (dirHint !== 0 && opts.length) {
        this._scrollActiveIntoView();
      } else {
        this._scrollSelectedIntoView();
      }
    }

    close(restoreFocus = false) {
      if (!this._open) return;
      this._open = false;
      this.removeAttribute('data-open');
      if (this._trigger) {
        this._trigger.setAttribute('aria-expanded', 'false');
        this._trigger.removeAttribute('aria-activedescendant');
        this._trigger.removeAttribute('aria-controls');
      }
      if (this._menu && this._menu.parentNode) {
        this._menu.remove();
      }
      if (openInstance === this) {
        openInstance = null;
      }
      if (restoreFocus && this._trigger) {
        this._trigger.focus();
      }
    }

    _renderMenu() {
      if (!this._menu) return;
      const opts = this.options;
      const curVal = this.value;
      const frag = document.createDocumentFragment();

      opts.forEach((opt, idx) => {
        const val = opt.value;
        const isSelected = val === curVal;
        const isDisabled = opt.disabled;
        const isActive = idx === this._activeIdx && !isDisabled;

        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'cs-select-option';
        btn.id = `cs-select-${this._uid}-opt-${idx}`;
        btn.setAttribute('role', 'option');
        btn.setAttribute('aria-selected', isSelected ? 'true' : 'false');
        btn.tabIndex = -1;
        if (isSelected) btn.classList.add('is-selected');
        if (isActive) {
          btn.classList.add('is-active');
          this._trigger.setAttribute('aria-activedescendant', btn.id);
        }
        if (isDisabled) btn.disabled = true;

        const body = document.createElement('span');
        body.className = 'cs-select-opt-body';
        if (opt.dataset.title) {
          const tEl = document.createElement('span');
          tEl.className = 'cs-select-opt-title';
          tEl.textContent = opt.dataset.title;
          body.append(tEl);
          if (opt.dataset.sub) {
            const sEl = document.createElement('span');
            sEl.className = 'cs-select-opt-sub';
            sEl.textContent = opt.dataset.sub;
            body.append(sEl);
          }
        } else {
          const tEl = document.createElement('span');
          tEl.className = 'cs-select-opt-title';
          tEl.textContent = opt.textContent.trim();
          body.append(tEl);
        }

        const check = document.createElement('span');
        check.className = 'cs-select-opt-check';
        check.innerHTML = isSelected ? CHECK_SVG : '';

        btn.append(body, check);

        btn.addEventListener('mouseenter', () => {
          if (isDisabled) return;
          this._activeIdx = idx;
          this._highlightActive();
        });
        btn.addEventListener('click', (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          if (isDisabled) return;
          this._selectIndex(idx);
        });

        frag.append(btn);
      });

      this._menu.replaceChildren(frag);
    }

    _highlightActive() {
      if (!this._menu) return;
      const items = this._menu.querySelectorAll('.cs-select-option');
      items.forEach((el, idx) => {
        const active = idx === this._activeIdx && !el.disabled;
        el.classList.toggle('is-active', active);
        if (active) this._trigger.setAttribute('aria-activedescendant', el.id);
      });
    }

    _scrollActiveIntoView() {
      if (!this._menu || this._activeIdx < 0) return;
      const el = this._menu.children[this._activeIdx];
      if (el) el.scrollIntoView({ block: 'nearest' });
    }

    _scrollSelectedIntoView() {
      if (!this._menu) return;
      const el = this._menu.querySelector('.cs-select-option.is-selected');
      if (el) el.scrollIntoView({ block: 'nearest' });
    }

    _moveActive(delta) {
      const opts = this.options;
      if (!opts.length) return;
      let idx = this._activeIdx;
      for (let step = 0; step < opts.length; step++) {
        idx = (idx + delta + opts.length) % opts.length;
        if (!opts[idx].disabled) {
          this._activeIdx = idx;
          this._highlightActive();
          this._scrollActiveIntoView();
          return;
        }
      }
    }

    _moveEdge(dir) {
      const opts = this.options;
      if (!opts.length) return;
      const range = dir > 0 ? opts.map((_, i) => i) : opts.map((_, i) => opts.length - 1 - i);
      for (const idx of range) {
        if (!opts[idx].disabled) {
          this._activeIdx = idx;
          this._highlightActive();
          this._scrollActiveIntoView();
          return;
        }
      }
    }

    _commitActive() {
      const opts = this.options;
      if (this._activeIdx >= 0 && this._activeIdx < opts.length && !opts[this._activeIdx].disabled) {
        this._selectIndex(this._activeIdx);
      } else {
        this.close(true);
      }
    }

    _selectIndex(idx) {
      const opts = this.options;
      const opt = opts[idx];
      if (!opt || opt.disabled) return;
      const nextVal = opt.value;
      const changed = nextVal !== this.value;
      this.value = nextVal;
      this.close(true);
      if (changed) {
        this.dispatchEvent(new Event('change', { bubbles: true }));
      }
    }

    _positionMenu() {
      if (!this._menu || !this._trigger) return;
      const rect = this._trigger.getBoundingClientRect();
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const gap = 6;
      const pad = 8;

      const minW = Math.max(Math.round(rect.width), 160);
      const maxW = Math.max(minW, Math.min(vw - pad * 2, 460));
      this._menu.style.minWidth = `${minW}px`;
      this._menu.style.maxWidth = `${maxW}px`;
      this._menu.style.maxHeight = '300px';
      this._menu.style.visibility = 'hidden';

      const mRect = this._menu.getBoundingClientRect();
      const spaceBelow = vh - rect.bottom - gap - pad;
      const spaceAbove = rect.top - gap - pad;
      const placeTop = spaceBelow < Math.min(mRect.height, 210) && spaceAbove > spaceBelow;
      const availH = Math.max(120, Math.min(300, placeTop ? spaceAbove : spaceBelow));
      this._menu.style.maxHeight = `${availH}px`;

      const finalRect = this._menu.getBoundingClientRect();
      const top = placeTop
        ? Math.max(pad, rect.top - gap - finalRect.height)
        : Math.min(vh - pad - finalRect.height, rect.bottom + gap);

      let left = rect.left;
      if (left + finalRect.width > vw - pad) {
        left = vw - pad - finalRect.width;
      }
      if (left < pad) left = pad;

      this._menu.dataset.placement = placeTop ? 'top' : 'bottom';
      this._menu.style.top = `${Math.round(top)}px`;
      this._menu.style.left = `${Math.round(left)}px`;
      this._menu.style.visibility = 'visible';
    }
  }

  if (!customElements.get('cs-option')) {
    customElements.define('cs-option', StudioOption);
  }
  if (!customElements.get('cs-select')) {
    customElements.define('cs-select', StudioSelect);
  }
})();
