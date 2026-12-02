'use strict';

/**
 * VERTYX Realtime Engine
 * - SSE (/realtime/stream/) como canal principal em tempo real
 * - Fallback automático a cada 20s caso SSE caia/indisponível
 * - Sincronização imediata ao abrir, retornar (visibilitychange/pageshow/focus/online) ou ao receber Push SW
 * - Deduplicação estrita por cursor + IDs/keys persistidos entre abas
 * - Alerta sonoro (Web Audio API), Notificação Push/Sistema e Toast + atualização parcial sem perder estado
 */
(function () {
  function initRealtime() {
    const body = document.body;
    if (!body || body.dataset.vxRealtime !== '1') return;

    const orgId = body.dataset.vxOrgId || '0';
    const userId = body.dataset.vxUserId || '0';
    const storageKey = `vx_rt_state_${orgId}_${userId}`;
    const soundKey = 'vx_rt_sound_enabled';

    let es = null;
    let fallbackTimer = null;
    let reconnectTimer = null;
    let domSyncTimer = null;
    let pendingDomRefresh = false;
    let syncingNow = false;
    let audioCtx = null;

    const pillEl = document.querySelector('[data-vx-realtime-pill]');
    const unreadEls = () => document.querySelectorAll('[data-vx-unread-badge]');
    const soundBtn = document.querySelector('[data-vx-sound-toggle]');
    const pushBtn = document.querySelector('[data-vx-enable-push]');
    const toastHost = document.getElementById('vx-realtime-toast-stack');

    function loadState() {
      try {
        const raw = localStorage.getItem(storageKey);
        if (raw) {
          const parsed = JSON.parse(raw);
          return {
            cursor: Number(parsed.cursor || 0),
            seen: Array.isArray(parsed.seen) ? parsed.seen.slice(-200) : [],
          };
        }
      } catch (e) {}
      return { cursor: 0, seen: [] };
    }

    function saveState(st) {
      try {
        localStorage.setItem(
          storageKey,
          JSON.stringify({
            cursor: Number(st.cursor || 0),
            seen: (st.seen || []).slice(-200),
          })
        );
      } catch (e) {}
    }

    let state = loadState();

    function isSoundEnabled() {
      try {
        return localStorage.getItem(soundKey) !== '0';
      } catch (e) {
        return true;
      }
    }

    function setSoundEnabled(enabled) {
      try {
        localStorage.setItem(soundKey, enabled ? '1' : '0');
      } catch (e) {}
      updateSoundButton();
    }

    function updateSoundButton() {
      if (!soundBtn) return;
      const on = isSoundEnabled();
      soundBtn.innerHTML = on
        ? '<i class="bi bi-volume-up-fill"></i> <span class="d-none d-md-inline">Som ativo</span>'
        : '<i class="bi bi-volume-mute-fill"></i> <span class="d-none d-md-inline">Som mudo</span>';
      soundBtn.title = on ? 'Alerta sonoro ligado (clique para silenciar)' : 'Alerta sonoro desligado (clique para ativar)';
      soundBtn.classList.toggle('btn-outline-secondary', !on);
      soundBtn.classList.toggle('btn-outline-info', on);
    }

    function unlockAudio() {
      const AudioClass = window.AudioContext || window.webkitAudioContext;
      if (!AudioClass) return null;
      if (!audioCtx) {
        try {
          audioCtx = new AudioClass();
        } catch (e) {
          return null;
        }
      }
      if (audioCtx.state === 'suspended') {
        audioCtx.resume().catch(() => {});
      }
      return audioCtx;
    }

    function playAlertChime() {
      if (!isSoundEnabled()) return;
      const ctx = unlockAudio();
      if (!ctx || ctx.state !== 'running') return;
      try {
        const now = ctx.currentTime;
        const notes = [880, 1174.66];
        notes.forEach((freq, idx) => {
          const osc = ctx.createOscillator();
          const gain = ctx.createGain();
          osc.type = 'sine';
          osc.frequency.setValueAtTime(freq, now + idx * 0.12);
          gain.gain.setValueAtTime(0.001, now + idx * 0.12);
          gain.gain.exponentialRampToValueAtTime(0.14, now + idx * 0.12 + 0.02);
          gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.12 + 0.24);
          osc.connect(gain);
          gain.connect(ctx.destination);
          osc.start(now + idx * 0.12);
          osc.stop(now + idx * 0.12 + 0.26);
        });
      } catch (e) {}
    }

    function updateStatusPill(mode) {
      if (!pillEl) return;
      if (mode === 'sse') {
        pillEl.className = 'badge rounded-pill text-bg-success d-inline-flex align-items-center gap-1';
        pillEl.innerHTML = '<span class="spinner-grow spinner-grow-sm" style="width:.45rem;height:.45rem;" aria-hidden="true"></span> Tempo real';
      } else if (mode === 'fallback') {
        pillEl.className = 'badge rounded-pill text-bg-warning d-inline-flex align-items-center gap-1';
        pillEl.textContent = 'Sincronização 20s';
      } else {
        pillEl.className = 'badge rounded-pill text-bg-secondary d-inline-flex align-items-center gap-1';
        pillEl.textContent = 'Conectando…';
      }
    }

    function updateUnreadBadge(count) {
      const n = Number(count || 0);
      unreadEls().forEach(el => {
        el.textContent = n > 99 ? '99+' : String(n);
        el.classList.toggle('d-none', n <= 0);
      });
    }

    function markSeen(ev) {
      const marker = ev.dedup_key || String(ev.id);
      if (state.seen.includes(marker)) return false;
      state.seen.push(marker);
      if (Number(ev.id || 0) > state.cursor) {
        state.cursor = Number(ev.id);
      }
      saveState(state);
      return true;
    }

    function renderToast(ev) {
      if (!toastHost) return;
      const wrapper = document.createElement('div');
      const urgent = ev.priority === 'URGENTE' || ev.priority === 'ALTA';
      wrapper.className = `toast show border-0 shadow-lg mb-2 ${urgent ? 'text-bg-danger' : 'text-bg-primary'}`;
      wrapper.setAttribute('role', 'alert');
      wrapper.style.minWidth = '280px';
      wrapper.style.maxWidth = '360px';

      const bodyDiv = document.createElement('div');
      bodyDiv.className = 'toast-body d-flex flex-column gap-1';

      const header = document.createElement('div');
      header.className = 'd-flex justify-content-between align-items-start gap-2';

      const strong = document.createElement('strong');
      strong.className = 'small';
      strong.textContent = ev.title || 'Nova atualização VERTYX';

      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'btn-close btn-close-white btn-sm';
      closeBtn.setAttribute('aria-label', 'Fechar');
      closeBtn.onclick = () => wrapper.remove();

      header.appendChild(strong);
      header.appendChild(closeBtn);
      bodyDiv.appendChild(header);

      if (ev.message) {
        const msg = document.createElement('div');
        msg.className = 'small opacity-90';
        msg.textContent = ev.message;
        bodyDiv.appendChild(msg);
      }

      if (ev.link) {
        const actions = document.createElement('div');
        actions.className = 'mt-1';
        const link = document.createElement('a');
        link.href = ev.link;
        link.className = 'btn btn-light btn-sm py-0 px-2 fw-semibold';
        link.textContent = 'Abrir agora';
        actions.appendChild(link);
        bodyDiv.appendChild(actions);
      }

      wrapper.appendChild(bodyDiv);
      toastHost.appendChild(wrapper);
      setTimeout(() => wrapper.remove(), 9000);
    }

    async function showSystemNotification(ev) {
      if (!('Notification' in window) || Notification.permission !== 'granted') return;
      const title = ev.title || 'Nova OS · VERTYX';
      const opts = {
        body: ev.message || 'Nova Ordem de Serviço recebida.',
        icon: '/static/pwa/icon-192.png',
        badge: '/static/pwa/icon-192.png',
        tag: ev.dedup_key || `vx-ev-${ev.id}`,
        renotify: true,
        data: { url: ev.link || '/tecnico/' },
      };
      try {
        if ('serviceWorker' in navigator) {
          const reg = await navigator.serviceWorker.getRegistration();
          if (reg && typeof reg.showNotification === 'function') {
            await reg.showNotification(title, opts);
            return;
          }
        }
        const n = new Notification(title, opts);
        n.onclick = () => {
          window.focus();
          if (ev.link) window.location.href = ev.link;
          n.close();
        };
      } catch (e) {}
    }

    function isUiBusyForSwap() {
      if (document.querySelector('.modal.show')) return true;
      const active = document.activeElement;
      if (active && ['INPUT', 'TEXTAREA', 'SELECT'].includes(active.tagName)) return true;
      return false;
    }

    async function performDomSync() {
      const regions = document.querySelectorAll('[data-vx-live-region]');
      if (!regions.length) return;
      if (isUiBusyForSwap()) {
        pendingDomRefresh = true;
        return;
      }
      pendingDomRefresh = false;
      try {
        const resp = await fetch(window.location.href, {
          cache: 'no-store',
          credentials: 'same-origin',
          headers: { 'X-VERTYX-Live-Sync': '1' },
        });
        if (!resp.ok) return;
        const html = await resp.text();
        const doc = new DOMParser().parseFromString(html, 'text/html');
        let swapped = false;
        document.querySelectorAll('[data-vx-live-region]').forEach(target => {
          const key = target.getAttribute('data-vx-live-region');
          const fresh = doc.querySelector(`[data-vx-live-region="${key}"]`);
          if (fresh && fresh.innerHTML !== target.innerHTML) {
            target.innerHTML = fresh.innerHTML;
            swapped = true;
          }
        });
        if (swapped) {
          window.dispatchEvent(new CustomEvent('vertyx:liveUpdated'));
        }
      } catch (e) {}
    }

    function scheduleDomSync() {
      if (domSyncTimer) clearTimeout(domSyncTimer);
      domSyncTimer = setTimeout(performDomSync, 200);
    }

    function handleIncomingEvents(events) {
      if (!Array.isArray(events) || !events.length) return;
      // Atualiza storage primeiro para sincronizar entre abas abertas
      state = loadState();
      let anyFresh = false;
      for (const ev of events) {
        if (!markSeen(ev)) continue;
        anyFresh = true;
        renderToast(ev);
        showSystemNotification(ev);
      }
      if (anyFresh) {
        playAlertChime();
        scheduleDomSync();
      }
    }

    async function syncNow(forceRefresh) {
      if (syncingNow || !navigator.onLine) return;
      syncingNow = true;
      try {
        state = loadState();
        const query = state.cursor ? `?since=${encodeURIComponent(state.cursor)}` : '';
        const resp = await fetch(`/realtime/updates/${query}`, {
          cache: 'no-store',
          credentials: 'same-origin',
          headers: { 'X-VERTYX-Live-Sync': '1' },
        });
        if (resp.status === 401 || resp.status === 403) {
          window.location.reload();
          return;
        }
        if (!resp.ok) return;
        const data = await resp.json();
        updateUnreadBadge(data.unread_notifications);
        if (typeof data.cursor === 'number' && data.cursor > state.cursor && (!data.events || !data.events.length)) {
          state.cursor = data.cursor;
          saveState(state);
        }
        if (data.events && data.events.length) {
          handleIncomingEvents(data.events);
        } else if (forceRefresh) {
          scheduleDomSync();
        }
      } catch (e) {
      } finally {
        syncingNow = false;
      }
    }

    function stopFallbackPolling() {
      if (fallbackTimer) {
        clearInterval(fallbackTimer);
        fallbackTimer = null;
      }
    }

    function startFallbackPolling() {
      updateStatusPill('fallback');
      if (fallbackTimer) return;
      fallbackTimer = setInterval(() => {
        syncNow(false);
      }, 20000);
    }

    function connectSSE() {
      if (!('EventSource' in window)) {
        startFallbackPolling();
        return;
      }
      if (es) {
        try { es.close(); } catch (e) {}
      }
      state = loadState();
      const sinceQuery = state.cursor ? `?since=${encodeURIComponent(state.cursor)}` : '';
      updateStatusPill('connecting');
      es = new EventSource(`/realtime/stream/${sinceQuery}`);

      es.addEventListener('connected', event => {
        stopFallbackPolling();
        if (reconnectTimer) {
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }
        updateStatusPill('sse');
        try {
          const data = JSON.parse(event.data || '{}');
          updateUnreadBadge(data.unread_notifications);
          if (typeof data.cursor === 'number' && data.cursor > state.cursor) {
            state.cursor = data.cursor;
            saveState(state);
          }
        } catch (e) {}
      });

      es.addEventListener('vertyx_update', event => {
        try {
          const ev = JSON.parse(event.data || '{}');
          handleIncomingEvents([ev]);
          // Sincroniza badge atualizada após chegada
          const currentBadge = document.querySelector('[data-vx-unread-badge]');
          if (currentBadge) {
            const curVal = Number(currentBadge.textContent || 0);
            updateUnreadBadge(curVal + 1);
          }
        } catch (e) {}
      });

      es.addEventListener('revoked', () => {
        try { es.close(); } catch (e) {}
        window.location.reload();
      });

      es.onerror = () => {
        startFallbackPolling();
        if (es && es.readyState === EventSource.CLOSED && !reconnectTimer) {
          reconnectTimer = setTimeout(() => {
            reconnectTimer = null;
            connectSSE();
          }, 10000);
        }
      };
    }

    function urlBase64ToUint8Array(base64String) {
      const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
      const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
      const rawData = window.atob(base64);
      const outputArray = new Uint8Array(rawData.length);
      for (let i = 0; i < rawData.length; ++i) {
        outputArray[i] = rawData.charCodeAt(i);
      }
      return outputArray;
    }

    function getCsrfToken() {
      const match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
      if (match) return decodeURIComponent(match[1]);
      const hidden = document.querySelector('input[name="csrfmiddlewaretoken"]');
      return hidden ? hidden.value : '';
    }

    async function syncPushSubscription() {
      if (!('Notification' in window) || !('serviceWorker' in navigator) || !('PushManager' in window)) {
        if (pushBtn) pushBtn.classList.add('d-none');
        return;
      }
      try {
        const cfgResp = await fetch('/realtime/push/config/', { cache: 'no-store', credentials: 'same-origin' });
        if (!cfgResp.ok) return;
        const cfg = await cfgResp.json();
        if (Notification.permission === 'default' && pushBtn) {
          pushBtn.classList.remove('d-none');
        } else if (pushBtn) {
          pushBtn.classList.add('d-none');
        }
        if (!cfg.enabled || !cfg.public_key || Notification.permission !== 'granted') return;
        const reg = await navigator.serviceWorker.ready;
        let sub = await reg.pushManager.getSubscription();
        if (!sub) {
          sub = await reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: urlBase64ToUint8Array(cfg.public_key),
          });
        }
        if (sub) {
          await fetch('/realtime/push/subscribe/', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
              'Content-Type': 'application/json',
              'X-CSRFToken': getCsrfToken(),
            },
            body: JSON.stringify(sub.toJSON()),
          });
        }
      } catch (e) {}
    }

    // Event bindings
    ['pointerdown', 'keydown', 'touchstart'].forEach(evt => {
      document.addEventListener(evt, unlockAudio, { once: true, passive: true });
    });

    if (soundBtn) {
      updateSoundButton();
      soundBtn.addEventListener('click', () => {
        unlockAudio();
        const next = !isSoundEnabled();
        setSoundEnabled(next);
        if (next) playAlertChime();
      });
    }

    if (pushBtn) {
      pushBtn.addEventListener('click', async () => {
        unlockAudio();
        if ('Notification' in window) {
          const perm = await Notification.requestPermission();
          if (perm === 'granted') {
            pushBtn.classList.add('d-none');
            await syncPushSubscription();
          }
        }
      });
    }

    // Retomar foco / abrir app: sincroniza imediatamente sem atraso
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        syncNow(true);
        if (!es || es.readyState === EventSource.CLOSED) {
          connectSSE();
        }
      }
    });
    window.addEventListener('focus', () => syncNow(false));
    window.addEventListener('pageshow', () => syncNow(true));
    window.addEventListener('online', () => {
      syncNow(true);
      connectSSE();
    });
    window.addEventListener('storage', e => {
      if (e.key === storageKey) {
        state = loadState();
      }
    });

    document.addEventListener('hidden.bs.modal', () => {
      if (pendingDomRefresh) performDomSync();
    });
    document.addEventListener('focusout', () => {
      if (pendingDomRefresh && !isUiBusyForSwap()) performDomSync();
    });

    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.addEventListener('message', event => {
        if (event.data && (event.data.type === 'VERTYX_PUSH_EVENT' || event.data.type === 'VERTYX_SYNC_NOW')) {
          syncNow(true);
        }
      });
    }

    // Boot
    syncNow(false).finally(() => {
      connectSSE();
      syncPushSubscription();
    });

    window.VERTYXRealtime = { syncNow, connectSSE };
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initRealtime);
  } else {
    initRealtime();
  }
})();
