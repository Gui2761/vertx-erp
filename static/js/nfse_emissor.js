(function () {
  const form = document.getElementById('formNfseEmissor');
  if (!form) return;

  const urlCnpj = form.dataset.urlCnpj;
  const urlCep = form.dataset.urlCep;
  const urlCliBase = form.dataset.urlCliente;
  const urlCtrBase = form.dataset.urlContrato;
  const urlCalc = form.dataset.urlCalcular;
  const fb = document.getElementById('lookupFeedback');

  function setMsg(txt, err) {
    if (!fb) return;
    fb.textContent = txt || '';
    fb.className = 'small mt-1 ' + (err ? 'text-danger' : 'text-info');
  }

  function revealCompleto() {
    document.querySelectorAll('.nfse-bloco-completo').forEach(el => el.classList.remove('d-none'));
    const inp = document.getElementById('inputModoTela');
    if (inp) inp.value = 'COMPLETA';
    const bdg = document.getElementById('nfseModoBadge');
    if (bdg) {
      bdg.textContent = 'Emissão Completa · Conferência & Cadastro Fiscal';
      bdg.className = 'badge text-bg-info mb-1';
    }
  }

  const btnModo = document.getElementById('btnModoCompleto');
  if (btnModo) btnModo.addEventListener('click', revealCompleto);

  async function runCalculo() {
    const body = new FormData(form);
    try {
      const resp = await fetch(urlCalc, { method: 'POST', body: body });
      const data = await resp.json();
      if (!data.ok) return;
      const fmt = v => 'R$ ' + parseFloat(v || '0').toFixed(2).replace('.', ',');
      document.getElementById('outBaseCalc').textContent = fmt(data.base_calculo);
      document.getElementById('outIssApurado').textContent = fmt(data.iss_apurado);
      document.getElementById('outIbsCbs').textContent = fmt(parseFloat(data.valor_ibs || 0) + parseFloat(data.valor_cbs || 0));
      document.getElementById('outTotalRet').textContent = fmt(data.total_retencoes);
      document.getElementById('outValorLiquido').textContent = fmt(data.valor_liquido);
    } catch (_) {}
  }

  document.querySelectorAll('.calc-trigger').forEach(el => {
    el.addEventListener('change', runCalculo);
    el.addEventListener('input', runCalculo);
  });

  const btnCnpj = document.getElementById('btnConsultarCnpj');
  if (btnCnpj) {
    btnCnpj.addEventListener('click', async () => {
      const cnpj = document.getElementById('tomadorCpfCnpj').value.trim();
      setMsg('Consultando CNPJ...', false);
      try {
        const resp = await fetch(urlCnpj + '?cnpj=' + encodeURIComponent(cnpj));
        const res = await resp.json();
        if (!res.ok) { setMsg(res.erro, true); return; }
        const d = res.dados;
        document.getElementById('tomadorRazao').value = d.razao_social || '';
        document.getElementById('tomadorFantasia').value = d.nome_fantasia || '';
        document.getElementById('tomadorCep').value = d.cep || '';
        document.getElementById('tomadorLogradouro').value = d.logradouro || '';
        document.getElementById('tomadorNumero').value = d.numero || 'S/N';
        document.getElementById('tomadorComplemento').value = d.complemento || '';
        document.getElementById('tomadorBairro').value = d.bairro || '';
        document.getElementById('tomadorCidade').value = d.municipio || '';
        document.getElementById('tomadorUf').value = d.uf || '';
        document.getElementById('tomadorIbge').value = d.codigo_municipio || '';
        document.getElementById('tomadorFone').value = d.telefone || '';
        document.getElementById('tomadorEmail').value = d.email || '';
        setMsg('Dados preenchidos via ' + (d.fonte || 'CNPJ') + '.', false);
      } catch (e) { setMsg('Falha na consulta do CNPJ.', true); }
    });
  }

  const btnCep = document.getElementById('btnConsultarCep');
  if (btnCep) {
    btnCep.addEventListener('click', async () => {
      const cep = document.getElementById('tomadorCep').value.trim();
      setMsg('Consultando CEP...', false);
      try {
        const resp = await fetch(urlCep + '?cep=' + encodeURIComponent(cep));
        const res = await resp.json();
        if (!res.ok) { setMsg(res.erro, true); return; }
        const d = res.dados;
        if (d.logradouro) document.getElementById('tomadorLogradouro').value = d.logradouro;
        if (d.bairro) document.getElementById('tomadorBairro').value = d.bairro;
        document.getElementById('tomadorCidade').value = d.municipio || '';
        document.getElementById('tomadorUf').value = d.uf || '';
        if (d.codigo_municipio) document.getElementById('tomadorIbge').value = d.codigo_municipio;
        setMsg('Endereço atualizado via ' + (d.fonte || 'CEP') + '.', false);
      } catch (e) { setMsg('Falha na consulta do CEP.', true); }
    });
  }

  const selCli = document.getElementById('selectCliente');
  if (selCli) {
    selCli.addEventListener('change', async () => {
      const id = selCli.value;
      if (!id) { revealCompleto(); return; }
      try {
        const resp = await fetch(urlCliBase.replace('/0/', '/' + id + '/'));
        const res = await resp.json();
        if (!res.ok) return;
        const c = res.cliente;
        document.getElementById('tomadorCpfCnpj').value = c.cpf_cnpj || '';
        document.getElementById('tomadorRazao').value = c.nome_razao_social || '';
        document.getElementById('tomadorFantasia').value = c.nome_fantasia || '';
        document.getElementById('tomadorIM').value = c.inscricao_municipal || '';
        document.getElementById('tomadorIE').value = c.inscricao_estadual || '';
        document.getElementById('tomadorCep').value = c.cep || '';
        document.getElementById('tomadorLogradouro').value = c.endereco || '';
        document.getElementById('tomadorNumero').value = c.numero || '';
        document.getElementById('tomadorComplemento').value = c.complemento || '';
        document.getElementById('tomadorBairro').value = c.bairro || '';
        document.getElementById('tomadorCidade').value = c.cidade || '';
        document.getElementById('tomadorUf').value = c.uf || '';
        document.getElementById('tomadorIbge').value = c.codigo_municipio || '';
        document.getElementById('tomadorFone').value = c.telefone || '';
        document.getElementById('tomadorEmail').value = c.email || '';
        document.getElementById('chkOrgaoPublico').checked = !!c.orgao_publico;
        document.getElementById('chkIssRetido').checked = !!c.reter_iss_padrao;
        if (!c.cadastro_completo) {
          revealCompleto();
          setMsg('Pendências fiscais detectadas: ' + c.campos_pendentes.map(p => p.rotulo).join(', '), true);
        } else {
          setMsg('Cliente com cadastro fiscal completo.', false);
        }
        runCalculo();
      } catch (_) {}
    });
  }

  const selCtr = document.getElementById('selectContrato');
  async function carregarContrato() {
    if (!selCtr || !selCtr.value) return;
    const comp = document.getElementById('inputCompetencia').value;
    const tipo = document.getElementById('selectTipoFaturamento').value;
    try {
      const url = urlCtrBase.replace('/0/', '/' + selCtr.value + '/') + '?competencia=' + encodeURIComponent(comp) + '&tipo_faturamento=' + encodeURIComponent(tipo);
      const resp = await fetch(url);
      const res = await resp.json();
      if (!res.ok) return;
      const ct = res.contrato;
      document.getElementById('valServicos').value = ct.valor;
      document.getElementById('textareaDescricao').value = ct.descricao;
      document.getElementById('ctrPregao').value = ct.numero_pregao || '';
      document.getElementById('ctrEmpenho').value = ct.numero_empenho || '';
      document.getElementById('chkIssRetido').checked = !!ct.iss_retido;
      if (ct.aliquota_iss) document.getElementById('valAliqIss').value = ct.aliquota_iss;
      if (ct.conta_bancaria_id) document.getElementById('selectContaBanco').value = String(ct.conta_bancaria_id);

      const dupBox = document.getElementById('alertaDuplicidadeContrato');
      if (ct.duplicatas && ct.duplicatas.length) {
        dupBox.classList.remove('d-none');
        dupBox.innerHTML = '<strong>Alerta de Duplicidade:</strong> Já existe(m) nota(s) emitida(s) para este contrato na competência: ' + ct.duplicatas.map(d => '#' + d.numero + ' (' + d.status + ')').join(', ');
      } else {
        dupBox.classList.add('d-none');
      }

      const boxOs = document.getElementById('boxOrdensAgrupadas');
      const listOs = document.getElementById('listaOrdensContainer');
      if (ct.ordens_disponiveis && ct.ordens_disponiveis.length) {
        boxOs.classList.remove('d-none');
        listOs.innerHTML = ct.ordens_disponiveis.map(o => `<label class="border rounded px-2 py-1"><input type="checkbox" name="ordens_ids" value="${o.pk}"> OS #${o.numero || o.pk}</label>`).join('');
      } else {
        boxOs.classList.add('d-none');
      }
      runCalculo();
    } catch (_) {}
  }
  if (selCtr) selCtr.addEventListener('change', carregarContrato);

  runCalculo();
})();
