/* -*- coding: utf-8 -*-
 * 页面级“下一步”引导。
 *
 * 刻意不做弹窗、遮罩或自动点击：页面状态变化时只更新一条提示，
 * 用户点操作按钮才滚动并聚焦目标控件。收起状态只保存在当前标签页会话。
 */
(function (global) {
  'use strict';

  function create(pageKey) {
    var root = document.getElementById('page-guide');
    var text = document.getElementById('page-guide-text');
    var action = document.getElementById('page-guide-action');
    var dismiss = document.getElementById('page-guide-dismiss');
    if (!root || !text || !action || !dismiss) return { update: function () {} };

    var storageKey = 'page-guide-dismissed:' + String(pageKey || 'page');
    var dismissed = false;
    try {
      dismissed = global.sessionStorage.getItem(storageKey) === '1';
    } catch (e) { /* 隐私模式禁用 storage 时仍可使用，只是不记忆收起状态 */ }
    var latest = null;

    function tr(key, fallback) {
      try {
        var value = global.I18N && global.I18N.t(key);
        return value && value !== key ? value : fallback;
      } catch (e) {
        return fallback;
      }
    }

    function sync() {
      root.classList.toggle('is-hidden', dismissed || !latest);
      updateStuck();
    }

    var stuckFrame = null;
    function updateStuck() {
      if (root.classList.contains('is-hidden')) {
        root.classList.remove('is-stuck');
        return;
      }
      var header = document.querySelector('.site-header');
      var stickyTop = 70;
      if (header) {
        var headerRect = header.getBoundingClientRect();
        stickyTop = Math.max(8, headerRect.bottom + 8);
        root.style.top = stickyTop + 'px';
      }
      var stuck = root.getBoundingClientRect().top <= stickyTop + 1;
      root.classList.toggle('is-stuck', stuck);
    }

    function scheduleStuckCheck() {
      if (stuckFrame !== null) return;
      stuckFrame = global.requestAnimationFrame(function () {
        stuckFrame = null;
        updateStuck();
      });
    }

    function update(next) {
      latest = next && next.text ? next : null;
      if (!latest) {
        sync();
        return;
      }
      text.textContent = latest.text;
      action.textContent = latest.action || '';
      action.dataset.target = latest.target || '';
      action.classList.toggle('is-hidden', !(latest.action && latest.target));
      sync();
    }

    action.addEventListener('click', function () {
      if (!latest || !latest.target) return;
      var target = document.getElementById(latest.target);
      if (!target) return;
      if (target.scrollIntoView) {
        target.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
      if (!target.hasAttribute('tabindex')
          && !/^(BUTTON|INPUT|SELECT|TEXTAREA|A)$/.test(target.tagName)) {
        target.setAttribute('tabindex', '-1');
      }
      try { target.focus({ preventScroll: true }); }
      catch (e) { try { target.focus(); } catch (e2) { /* ignore */ } }
      target.classList.add('is-guide-target');
      global.setTimeout(function () {
        target.classList.remove('is-guide-target');
      }, 1400);
    });

    dismiss.addEventListener('click', function () {
      dismissed = true;
      try { global.sessionStorage.setItem(storageKey, '1'); } catch (e) {}
      sync();
    });
    dismiss.title = tr('guide.dismiss', '收起引导');
    dismiss.setAttribute('aria-label', dismiss.title);
    document.addEventListener('langchange', function () {
      dismiss.title = tr('guide.dismiss', '收起引导');
      dismiss.setAttribute('aria-label', dismiss.title);
      if (latest) update(latest);
    });
    global.addEventListener('scroll', scheduleStuckCheck, { passive: true });
    global.addEventListener('resize', scheduleStuckCheck);
    updateStuck();

    return { update: update };
  }

  global.PageGuide = { create: create };
})(window);
