(() => {
  const boards = new WeakMap();

  window.mountDatasetComparison = (id, reset) => requestAnimationFrame(() => {
    const root = document.getElementById(`c${id}`);
    if (!root) return;
    const previous = boards.get(root);
    previous?.dispose();
    const saved = reset ? new Map() : previous?.saved ?? new Map();
    const abort = new AbortController();
    const options = { signal: abort.signal };
    const columns = [...root.querySelectorAll('[data-compare-column]')].map(element => {
      const key = element.dataset.compareColumn;
      const rows = [...element.querySelectorAll('[data-compare-anchor]')];
      const state = saved.get(key) ?? { linked: true, position: null };
      saved.set(key, state);
      const toggle = element.querySelector('.compare-link input');
      toggle.checked = state.linked;
      return {
        rows, state, toggle,
        anchors: new Map(rows.map(row => [row.dataset.compareAnchor, row])),
        scroll: element.querySelector('.compare-scroll'),
        spacer: element.querySelector('.compare-scroll-spacer'),
        commandedTop: null,
      };
    });
    const jumps = [...root.querySelectorAll('[data-compare-jump]')];
    const linked = () => columns.filter(column => column.state.linked);
    const offset = (column, row) =>
      row.getBoundingClientRect().top - column.scroll.getBoundingClientRect().top + column.scroll.scrollTop;

    function currentPosition(column) {
      const top = column.scroll.scrollTop;
      let anchor = column.rows[0];
      for (const row of column.rows) {
        if (offset(column, row) > top + 0.5) break;
        anchor = row;
      }
      return { key: anchor.dataset.compareAnchor, within: Math.max(0, top - offset(column, anchor)) };
    }

    function move(column, position) {
      if (!position) {
        column.state.position = currentPosition(column);
        return;
      }
      const row = column.anchors.get(position.key) ?? column.rows[0];
      const within = row.dataset.compareAnchor === position.key
        ? Math.min(position.within, Math.max(0, row.offsetHeight - 1)) : 0;
      const top = offset(column, row) + within;
      if (Math.abs(column.scroll.scrollTop - top) >= 0.5) {
        column.scroll.scrollTop = top;
        column.commandedTop = column.scroll.scrollTop;
      }
      column.state.position = currentPosition(column);
    }

    function highlight(position, hasLinked) {
      for (const button of jumps) {
        button.disabled = !hasLinked;
        if (hasLinked && position?.key === button.dataset.compareJump) {
          button.setAttribute('aria-current', 'location');
        } else {
          button.removeAttribute('aria-current');
        }
      }
    }

    function align() {
      const active = linked();
      const position = active[0]?.state.position;
      for (const column of columns) {
        if (column.state.linked) continue;
        for (const row of column.rows) {
          row.style.minHeight = '';
          row.style.removeProperty('--compare-chart-heading');
        }
      }
      for (const [index] of (active[0]?.rows ?? []).entries()) {
        const rows = active.map(column => column.rows[index]);
        const heading = Math.max(0, ...rows.map(row =>
          row.querySelector('.compare-chart-heading-content')?.offsetHeight ?? 0));
        for (const row of rows) row.style.setProperty('--compare-chart-heading', `${heading}px`);
      }
      const heights = (active[0]?.rows ?? []).map((_, index) =>
        Math.max(...active.map(column => Math.ceil(column.rows[index].firstElementChild.getBoundingClientRect().height) + 1)));
      for (const column of columns) {
        if (column.state.linked) {
          column.rows.forEach((row, index) => { row.style.minHeight = `${heights[index]}px`; });
        }
        const last = column.rows.at(-1);
        column.spacer.style.height = `${Math.max(0, column.scroll.clientHeight - last.offsetHeight)}px`;
        move(column, column.state.linked ? position : column.state.position);
      }
      highlight(active[0]?.state.position, active.length > 0);
    }

    const observer = new ResizeObserver(align);
    boards.set(root, { saved, dispose: () => { abort.abort(); observer.disconnect(); } });
    if (!columns.length) return;

    for (const column of columns) {
      column.scroll.addEventListener('scroll', () => {
        if (column.commandedTop !== null && Math.abs(column.scroll.scrollTop - column.commandedTop) < 0.5) {
          column.commandedTop = null;
          return;
        }
        column.commandedTop = null;
        column.state.position = currentPosition(column);
        if (!column.state.linked) return;
        for (const peer of linked()) {
          if (peer !== column) move(peer, column.state.position);
        }
        highlight(column.state.position, true);
      }, { ...options, passive: true });
      column.toggle.addEventListener('change', () => {
        column.state.position = currentPosition(column);
        column.state.linked = column.toggle.checked;
        align();
      }, options);
      observer.observe(column.scroll);
      for (const row of column.rows) observer.observe(row.firstElementChild);
    }
    for (const button of jumps) {
      button.addEventListener('click', () => {
        const active = linked();
        const position = { key: button.dataset.compareJump, within: 0 };
        for (const column of active) move(column, position);
        highlight(position, active.length > 0);
      }, options);
    }
    align();
  });
})();
