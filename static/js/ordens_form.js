(() => {
  const form = document.querySelector('#os-form-principal');
  if (!form) return;

  const clienteSel = document.querySelector('#id_cliente');
  const unidadeSel = document.querySelector('#id_unidade');
  const contratoSel = document.querySelector('#id_contrato');
  const equipamentoSel = document.querySelector('#id_equipamento');
  const incluirSemVinculo = document.querySelector('#id_incluir_sem_vinculo');
  const avisoVinculo = document.querySelector('#os-aviso-vinculo');
  const quickToggle = document.querySelector('#btn-toggle-equipamento-rapido');
  const quickPanel = document.querySelector('#painel-equipamento-rapido');
  const quickSaveBtn = document.querySelector('#btn-salvar-equipamento-rapido');
  const quickFeedback = document.querySelector('#equipamento-rapido-feedback');

  const dataNode = document.querySelector('#os-form-opcoes');
  let dataset = dataNode ? JSON.parse(dataNode.textContent) : { unidades: [], contratos: [], equipamentos: [] };

  function repopulate(select, rows, formatLabel, emptyLabel) {
    if (!select) return;
    const prev = select.value;
    select.replaceChildren(new Option(emptyLabel || '---------', ''));
    for (const r of rows) {
      select.add(new Option(formatLabel(r), String(r.id)));
    }
    if ([...select.options].some((o) => o.value === prev)) {
      select.value = prev;
    }
  }

  function filterUnits() {
    if (!clienteSel || !unidadeSel) return;
    const cid = String(clienteSel.value || '');
    const contractId = String(contratoSel ? contratoSel.value || '' : '');
    let units = dataset.unidades.filter((u) => !cid || String(u.cliente_id) === cid);
    if (contractId) {
      const c = dataset.contratos.find((x) => String(x.id) === contractId);
      if (c && Array.isArray(c.unidades) && c.unidades.length) {
        const allowed = new Set(c.unidades.map(String));
        units = units.filter((u) => allowed.has(String(u.id)));
      }
    }
    repopulate(unidadeSel, units, (u) => u.nome, 'Todas / Sem unidade específica');
  }

  function filterContracts() {
    if (!clienteSel || !contratoSel) return;
    const cid = String(clienteSel.value || '');
    const contracts = dataset.contratos.filter((c) => !cid || String(c.cliente_id) === cid);
    repopulate(contratoSel, contracts, (c) => c.numero, '---------');
  }

  function filterEquipment() {
    if (!equipamentoSel) return;
    const cid = String(clienteSel ? clienteSel.value || '' : '');
    const uid = String(unidadeSel ? unidadeSel.value || '' : '');
    const showUnlinked = Boolean(incluirSemVinculo && incluirSemVinculo.checked);

    const rows = dataset.equipamentos.filter((e) => {
      if (cid && String(e.cliente_id) !== cid) return false;
      if (!uid) return true;
      if (String(e.unidade_id || '') === uid) return true;
      if (showUnlinked && !e.unidade_id) return true;
      return false;
    });

    repopulate(
      equipamentoSel,
      rows,
      (e) => (e.unidade_id ? e.nome : `${e.nome} (Sem vínculo com UBS)`),
      'Sem equipamento vinculado (abrir só pela unidade)'
    );

    if (avisoVinculo) {
      const selected = dataset.equipamentos.find((e) => String(e.id) === String(equipamentoSel.value || ''));
      const needsFlag = Boolean(uid && (!selected || !selected.unidade_id));
      avisoVinculo.classList.toggle('d-none', !needsFlag);
    }
  }

  if (clienteSel) {
    clienteSel.addEventListener('change', () => {
      filterContracts();
      filterUnits();
      filterEquipment();
    });
  }
  if (contratoSel) {
    contratoSel.addEventListener('change', () => {
      filterUnits();
      filterEquipment();
    });
  }
  if (unidadeSel) {
    unidadeSel.addEventListener('change', filterEquipment);
  }
  if (incluirSemVinculo) {
    incluirSemVinculo.addEventListener('change', filterEquipment);
  }
  if (equipamentoSel) {
    equipamentoSel.addEventListener('change', filterEquipment);
  }

  if (quickToggle && quickPanel) {
    quickToggle.addEventListener('click', () => {
      quickPanel.classList.toggle('d-none');
    });
  }

  if (quickSaveBtn) {
    quickSaveBtn.addEventListener('click', async () => {
      const url = quickSaveBtn.dataset.url;
      const csrf = form.querySelector('input[name="csrfmiddlewaretoken"]')?.value || '';
      const cid = clienteSel ? clienteSel.value : '';
      const uid = unidadeSel ? unidadeSel.value : '';
      const nome = (document.querySelector('#quick-eq-nome')?.value || '').trim();
      const categoria = document.querySelector('#quick-eq-categoria')?.value || '';
      const serie = (document.querySelector('#quick-eq-serie')?.value || '').trim();
      const patrimonio = (document.querySelector('#quick-eq-patrimonio')?.value || '').trim();
      const vincular = document.querySelector('#quick-eq-vincular')?.checked ? '1' : '0';

      if (!cid || !nome) {
        if (quickFeedback) quickFeedback.textContent = 'Selecione o cliente e informe o nome do equipamento.';
        return;
      }

      quickSaveBtn.disabled = true;
      if (quickFeedback) quickFeedback.textContent = 'Salvando...';
      try {
        const body = new URLSearchParams({
          cliente_id: cid,
          unidade_id: uid,
          nome,
          categoria_id: categoria,
          numero_serie: serie,
          patrimonio,
          vincular_unidade: vincular,
        });
        const resp = await fetch(url, {
          method: 'POST',
          headers: {
            'X-CSRFToken': csrf,
            'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
          },
          body: body.toString(),
        });
        const json = await resp.json();
        if (!resp.ok) {
          if (quickFeedback) quickFeedback.textContent = json.erro || 'Erro ao cadastrar equipamento.';
          return;
        }
        dataset.equipamentos.push(json.equipamento);
        if (!json.equipamento.unidade_id && incluirSemVinculo) {
          incluirSemVinculo.checked = true;
        }
        filterEquipment();
        if (equipamentoSel) equipamentoSel.value = String(json.equipamento.id);
        filterEquipment();
        if (quickFeedback) quickFeedback.textContent = 'Equipamento cadastrado e selecionado!';
        if (quickPanel) quickPanel.classList.add('d-none');
      } catch (err) {
        if (quickFeedback) quickFeedback.textContent = 'Falha de comunicação ao cadastrar equipamento.';
      } finally {
        quickSaveBtn.disabled = false;
      }
    });
  }

  filterContracts();
  filterUnits();
  filterEquipment();

  const DRAFT_KEY = 'vertyx_os_draft_v1';
  const DRAFT_FIELDS = ['cliente', 'contrato', 'unidade', 'equipamento', 'tipo_atendimento', 'prioridade', 'tecnico', 'agendada_para', 'agendada_ate', 'prazo', 'defeito', 'observacoes'];
  const novaUnidadeBtn = document.querySelector('#btn-nova-unidade-campo');
  const novoEqBtn = document.querySelector('#btn-novo-equipamento-campo');

  function saveOsDraft() {
    const draft = {};
    for (const name of DRAFT_FIELDS) {
      const el = form.querySelector(`[name="${name}"]`);
      if (el) draft[name] = el.value;
    }
    if (incluirSemVinculo) draft._incluir_sem_vinculo = incluirSemVinculo.checked;
    try {
      sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
    } catch (e) {}
  }

  function restoreOsDraftIfReturning() {
    const qs = new URLSearchParams(window.location.search);
    const createdUnit = qs.get('created_unidade');
    const createdEq = qs.get('created_equipamento');
    if (!createdUnit && !createdEq) return;
    try {
      const raw = sessionStorage.getItem(DRAFT_KEY);
      if (!raw) return;
      const draft = JSON.parse(raw);
      if (draft.cliente && clienteSel && !qs.get('cliente')) clienteSel.value = draft.cliente;
      filterContracts();
      if (draft.contrato && contratoSel) contratoSel.value = draft.contrato;
      filterUnits();
      if (createdUnit && unidadeSel) {
        unidadeSel.value = createdUnit;
      } else if (draft.unidade && unidadeSel) {
        unidadeSel.value = draft.unidade;
      }
      if (createdEq) {
        const createdObj = dataset.equipamentos.find((e) => String(e.id) === String(createdEq));
        if (createdObj && !createdObj.unidade_id && incluirSemVinculo) incluirSemVinculo.checked = true;
      } else if (draft._incluir_sem_vinculo && incluirSemVinculo) {
        incluirSemVinculo.checked = true;
      }
      filterEquipment();
      if (createdEq && equipamentoSel) {
        equipamentoSel.value = createdEq;
      } else if (draft.equipamento && equipamentoSel) {
        equipamentoSel.value = draft.equipamento;
      }
      filterEquipment();
      for (const name of DRAFT_FIELDS) {
        if (['cliente', 'contrato', 'unidade', 'equipamento'].includes(name)) continue;
        const el = form.querySelector(`[name="${name}"]`);
        if (el && draft[name] !== undefined && !el.value) el.value = draft[name];
      }
    } catch (e) {}
  }

  function prepareExternalCreateLink(linkEl, isEquipment) {
    if (!linkEl) return;
    linkEl.addEventListener('click', () => {
      saveOsDraft();
      const base = linkEl.dataset.baseUrl || linkEl.getAttribute('href').split('?')[0];
      const nextTarget = '/ordens/nova/';
      const params = new URLSearchParams({ next: nextTarget });
      if (clienteSel && clienteSel.value) params.set('cliente', clienteSel.value);
      if (contratoSel && contratoSel.value && !isEquipment) params.set('contrato', contratoSel.value);
      if (isEquipment && unidadeSel && unidadeSel.value) params.set('unidade', unidadeSel.value);
      linkEl.href = `${base}?${params.toString()}`;
    });
  }

  prepareExternalCreateLink(novaUnidadeBtn, false);
  prepareExternalCreateLink(novoEqBtn, true);
  restoreOsDraftIfReturning();
  form.addEventListener('submit', () => {
    try { sessionStorage.removeItem(DRAFT_KEY); } catch (e) {}
  });
})();
