/* Report tables: every `.report-scroll` box (a report table's scroll
   window) gets
   - a toolbar with an "Expand table" button (full-screen view; Esc or the
     button again closes it),
   - an always-visible horizontal scrollbar strip under the table, kept in
     step with the table, for tables wider than the screen,
   - click-and-drag panning with the mouse (touch screens already pan
     natively).
   Display only: nothing here changes what a report shows or submits. */
(function () {
  'use strict';

  var NO_DRAG = 'a, button, input, select, textarea, label, summary';

  function init(box) {
    if (box.dataset.reportScrollReady) return;
    box.dataset.reportScrollReady = '1';

    var frame = document.createElement('div');
    frame.className = 'report-scroll-frame';
    box.parentNode.insertBefore(frame, box);

    var toolbar = document.createElement('div');
    toolbar.className = 'report-scroll-toolbar';
    toolbar.innerHTML =
      '<span class="report-scroll-hint small text-muted">' +
      '<i class="bi bi-arrows-move me-1"></i>Drag the table, or use the scrollbar below it, to see the other columns.' +
      '</span>' +
      '<button type="button" class="btn btn-sm btn-outline-secondary report-expand-btn">' +
      '<i class="bi bi-arrows-fullscreen me-1"></i>Expand table</button>';
    frame.appendChild(toolbar);
    frame.appendChild(box);

    var rail = document.createElement('div');
    rail.className = 'report-hscroll';
    rail.setAttribute('aria-hidden', 'true');
    rail.title = 'Scroll the table sideways';
    var railInner = document.createElement('div');
    railInner.className = 'report-hscroll-inner';
    rail.appendChild(railInner);
    frame.appendChild(rail);

    var hint = toolbar.querySelector('.report-scroll-hint');
    var expandBtn = toolbar.querySelector('.report-expand-btn');

    function refresh() {
      railInner.style.width = box.scrollWidth + 'px';
      var wide = box.scrollWidth > box.clientWidth + 1;
      frame.classList.toggle('has-hscroll', wide);
      hint.style.visibility = wide ? '' : 'hidden';
      if (Math.abs(rail.scrollLeft - box.scrollLeft) > 1) rail.scrollLeft = box.scrollLeft;
    }

    // Keep the strip and the table in step, whichever one moved.
    rail.addEventListener('scroll', function () {
      if (Math.abs(box.scrollLeft - rail.scrollLeft) > 1) box.scrollLeft = rail.scrollLeft;
    });
    box.addEventListener('scroll', function () {
      if (Math.abs(rail.scrollLeft - box.scrollLeft) > 1) rail.scrollLeft = box.scrollLeft;
    });

    // Click-and-drag panning (mouse / pen only).
    var drag = null;
    var suppressClick = false;
    box.addEventListener('pointerdown', function (e) {
      if (e.pointerType === 'touch' || e.button !== 0 || e.target.closest(NO_DRAG)) return;
      drag = { x: e.clientX, y: e.clientY, left: box.scrollLeft, top: box.scrollTop, moved: false, id: e.pointerId };
    });
    box.addEventListener('pointermove', function (e) {
      if (!drag || e.pointerId !== drag.id) return;
      var dx = e.clientX - drag.x;
      var dy = e.clientY - drag.y;
      if (!drag.moved && Math.abs(dx) + Math.abs(dy) < 5) return;
      if (!drag.moved) {
        drag.moved = true;
        box.classList.add('is-dragging');
        try { box.setPointerCapture(drag.id); } catch (err) { /* ignore */ }
      }
      box.scrollLeft = drag.left - dx;
      box.scrollTop = drag.top - dy;
      e.preventDefault();
    });
    function endDrag() {
      if (!drag) return;
      if (drag.moved) suppressClick = true;
      box.classList.remove('is-dragging');
      drag = null;
    }
    box.addEventListener('pointerup', endDrag);
    box.addEventListener('pointercancel', endDrag);
    // A drag that ends over a link shouldn't also open it.
    box.addEventListener('click', function (e) {
      if (suppressClick) { e.preventDefault(); e.stopPropagation(); suppressClick = false; }
    }, true);

    function setExpanded(on) {
      frame.classList.toggle('is-expanded', on);
      document.body.classList.toggle('report-expanded-open', on);
      expandBtn.innerHTML = on
        ? '<i class="bi bi-fullscreen-exit me-1"></i>Close expanded view'
        : '<i class="bi bi-arrows-fullscreen me-1"></i>Expand table';
      refresh();
    }
    expandBtn.addEventListener('click', function () { setExpanded(!frame.classList.contains('is-expanded')); });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && frame.classList.contains('is-expanded')) setExpanded(false);
    });

    window.addEventListener('resize', refresh);
    if (window.ResizeObserver) new ResizeObserver(refresh).observe(box);
    refresh();
  }

  function initAll() {
    Array.prototype.forEach.call(document.querySelectorAll('.report-scroll'), init);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initAll);
  } else {
    initAll();
  }
})();
