'use strict';
(() => {
  const form = document.getElementById('os-sign-form') || document.getElementById('termo-sign-form');
  const canvas = document.getElementById('signature-canvas');
  if (!canvas || !form) return;

  const hiddenPrimary = document.getElementById('id_imagem') || document.getElementById('id_assinatura_responsavel');
  const hiddenTech = document.getElementById('id_imagem_tecnico') || document.getElementById('id_assinatura_tecnico');
  const message = document.getElementById('signature-message');
  const techCanvas = document.getElementById('technician-signature-canvas');

  function bindPad(targetCanvas, clearBtnId, targetInput, onStartMessage) {
    if (!targetCanvas || !targetInput) return { hasInk: () => false };
    const ctx = targetCanvas.getContext('2d');
    ctx.lineWidth = 3;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.strokeStyle = '#102d42';
    let drawing = false;
    let ink = false;
    let activePointer = null;

    function point(event) {
      const rect = targetCanvas.getBoundingClientRect();
      return [
        (event.clientX - rect.left) * targetCanvas.width / rect.width,
        (event.clientY - rect.top) * targetCanvas.height / rect.height,
      ];
    }

    function clear(showMsg) {
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, targetCanvas.width, targetCanvas.height);
      targetInput.value = '';
      ink = false;
      drawing = false;
      activePointer = null;
      if (showMsg && message) {
        message.textContent = 'Área limpa. Você pode refazer a assinatura.';
      }
    }

    clear(false);

    targetCanvas.addEventListener('pointerdown', event => {
      if (!event.isPrimary || (event.pointerType === 'mouse' && event.button !== 0)) return;
      event.preventDefault();
      activePointer = event.pointerId;
      targetCanvas.setPointerCapture(event.pointerId);
      drawing = true;
      ctx.beginPath();
      ctx.moveTo(...point(event));
      if (onStartMessage && message) message.textContent = '';
    });

    targetCanvas.addEventListener('pointermove', event => {
      if (!drawing || event.pointerId !== activePointer) return;
      event.preventDefault();
      ctx.lineTo(...point(event));
      ctx.stroke();
      ink = true;
    });

    ['pointerup', 'pointercancel', 'lostpointercapture'].forEach(type => {
      targetCanvas.addEventListener(type, event => {
        if (event.pointerId === activePointer) {
          drawing = false;
          activePointer = null;
        }
      });
    });

    const clearBtn = document.getElementById(clearBtnId);
    if (clearBtn) {
      clearBtn.addEventListener('click', () => clear(Boolean(onStartMessage)));
    }

    return {
      hasInk: () => ink,
      exportPng: () => targetCanvas.toDataURL('image/png'),
    };
  }

  const primaryPad = bindPad(canvas, 'clear-signature', hiddenPrimary, true);
  const techPad = bindPad(techCanvas, 'clear-technician-signature', hiddenTech, false);

  form.addEventListener('submit', event => {
    if (!primaryPad.hasInk()) {
      event.preventDefault();
      if (message) message.textContent = 'Desenhe a assinatura do responsável antes de confirmar.';
      canvas.focus();
      return;
    }
    hiddenPrimary.value = primaryPad.exportPng();
    if (techCanvas && hiddenTech && techPad.hasInk()) {
      hiddenTech.value = techPad.exportPng();
    }
    const submitBtn = document.getElementById('confirm-signature');
    if (submitBtn) submitBtn.disabled = true;
  });
})();
