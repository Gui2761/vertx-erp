"""Orquestrador Unificado Multi-Tenant de NFS-e (SEFIN Nacional + Gateways Multi-Município).

Ponto único de entrada para emitir, consultar e cancelar NFS-e a partir do Hub Fiscal,
Contratos ou Ordens de Serviço em qualquer município do Brasil.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from gestao.permissions import require
from gestao.services import audit, write
from operacao import models as m
from platform_core.context import current_organization
from fiscal.motors import resolver
from fiscal.nfse.config_vault import get_nfse_config
from fiscal.nfse.contracts import DadosDPS
from fiscal.nfse.dps import gerar_chave_dps
from fiscal.nfse.utils import digits, montar_danfse_payload_de_doc
from fiscal.tributaria import gerar_nota_json_rtc


def _garantir_contexto_nfse(
    org,
    estabelecimento,
    cfg_nfse: dict[str, Any],
    *,
    ambiente: str,
    motor: str,
    serie: str,
) -> tuple[m.ConfiguracaoFiscal, m.SerieFiscal]:
    cfg_qs = m.ConfiguracaoFiscal.objects.filter(
        organization=org,
        estabelecimento=estabelecimento,
        tipo='NFSE',
        ambiente=ambiente,
    ).order_by('-versao')
    cfg_fiscal = cfg_qs.first()
    if cfg_fiscal is None:
        cfg_fiscal = m.ConfiguracaoFiscal(
            organization=org,
            estabelecimento=estabelecimento,
            tipo='NFSE',
            ambiente=ambiente,
            versao=1,
            motor=motor,
            habilitada=True,
        )
        cfg_fiscal._service_write = True
        cfg_fiscal.save()
    elif cfg_fiscal.motor != motor or not cfg_fiscal.habilitada:
        # Motor legado NFSE_ADN_HOM só aceita HOMOLOGACAO; converte para NFSE_ADN se preciso
        effective_motor = 'NFSE_ADN' if (motor == 'NFSE_ADN_HOM' and ambiente != 'HOMOLOGACAO') else motor
        cfg_fiscal.motor = effective_motor
        cfg_fiscal.habilitada = True
        cfg_fiscal._service_write = True
        cfg_fiscal.save()

    serie_obj, _ = m.SerieFiscal.objects.get_or_create(
        organization=org,
        estabelecimento=estabelecimento,
        tipo='NFSE',
        ambiente=ambiente,
        serie=serie or '1',
        defaults={'proximo_numero': int(cfg_nfse.get('proximo_numero_dps') or 1)},
    )
    return cfg_fiscal, serie_obj


def emitir_nfse_universal(
    user,
    estabelecimento,
    *,
    cliente,
    codigo_servico: str = '',
    municipio: str = '',
    descricao: str,
    valor: Decimal,
    ordem=None,
    aliquota_iss: Decimal | None = None,
    regime_transicao: str | None = '2026_TESTE',
    rtc_override: dict[str, Any] | None = None,
    motor_override: str | None = None,
    ambiente_override: str | None = None,
    chave_privada=None,
    certificado=None,
    cliente_gateway=None,
    cliente_adn=None,
) -> dict[str, Any]:
    """Emite NFS-e usando o motor configurado para a organização (SEFIN/ADN ou Gateway)."""
    require(user, 'fiscal_emitir')
    org = current_organization()
    if not org:
        raise ValidationError('Organização ativa é obrigatória.')
    if estabelecimento and estabelecimento.organization_id != org.pk:
        raise ValidationError('Estabelecimento fora da organização ativa.')

    cfg_nfse = get_nfse_config(org, filial=estabelecimento)
    amb = str(ambiente_override or cfg_nfse.get('ambiente') or 'HOMOLOGACAO').upper()
    if amb not in ('SIMULACAO', 'HOMOLOGACAO', 'PRODUCAO'):
        amb = 'HOMOLOGACAO'

    motor_slug = str(motor_override or cfg_nfse.get('motor') or 'NFSE_ADN').upper()
    if amb == 'SIMULACAO' and motor_slug in ('NFSE_ADN_HOM',):
        motor_slug = 'NFSE_ADN'
    if amb == 'PRODUCAO' and motor_slug == 'NFSE_ADN_HOM':
        motor_slug = 'NFSE_ADN'

    cod_svc = (codigo_servico or cfg_nfse.get('codigo_servico_padrao') or '01.07.01').strip()
    mun_ibge = digits(municipio or cfg_nfse.get('municipio_ibge') or getattr(getattr(estabelecimento, 'perfil_fiscal', None), 'municipio_ibge', '')).zfill(7)[:7]
    if not mun_ibge or mun_ibge == '0000000':
        raise ValidationError('Informe o código IBGE do município (7 dígitos) antes de emitir a NFS-e.')

    aliq_dec = (
        Decimal(str(aliquota_iss))
        if aliquota_iss is not None
        else Decimal(str(cfg_nfse.get('aliquota_iss') or '5.00').replace(',', '.'))
    ).quantize(Decimal('0.01'))

    serie_str = str(cfg_nfse.get('serie_dps') or '1')

    with transaction.atomic():
        cfg_fiscal, serie_obj = _garantir_contexto_nfse(
            org,
            estabelecimento,
            cfg_nfse,
            ambiente=amb,
            motor=motor_slug,
            serie=serie_str,
        )
        serie_locked = m.SerieFiscal.objects.select_for_update().get(pk=serie_obj.pk)
        numero_dps = serie_locked.proximo_numero
        serie_locked.proximo_numero += 1
        write(serie_locked)

        nota_json = None
        rtc_params = rtc_override
        if rtc_params or regime_transicao:
            nota_json = gerar_nota_json_rtc(
                [{
                    'nItem': '1',
                    'descricao': descricao or 'Serviço NFS-e',
                    'valor_base': str(valor),
                    **({'rtc': rtc_params} if rtc_params else {}),
                }],
                numero=str(numero_dps),
                chave='',
                modelo='NFSE',
                serie=serie_locked.serie,
                data_emissao=timezone.now().isoformat(timespec='seconds'),
                regime_transicao=regime_transicao or '2026_TESTE',
                default_params=rtc_params,
            )

        impostos_dict = {
            'aliquota_iss': f'{aliq_dec:.2f}',
            'exigibilidade_iss': cfg_nfse.get('exigibilidade_iss', '1'),
            'retencao_iss': cfg_nfse.get('retencao_iss', '1'),
            'opcao_simples': cfg_nfse.get('opcao_simples', '2'),
            'regime_especial': cfg_nfse.get('regime_especial', ''),
        }
        if rtc_override:
            impostos_dict['rtc'] = rtc_override

        snap_inicial = {
            'modo_emissao': 'NORMAL',
            'motor_nfse': motor_slug,
            'numero_dps': str(numero_dps),
            'nota_json': nota_json or {},
        }

        doc = m.DocumentoFiscal.objects.create(
            estabelecimento=estabelecimento,
            configuracao_fiscal=cfg_fiscal,
            serie_fiscal=serie_locked,
            tipo='NFSE',
            modelo='NFSE',
            ambiente=amb,
            serie=serie_locked.serie,
            numero=str(numero_dps),
            cliente=cliente,
            ordem=ordem,
            municipio=mun_ibge,
            codigo_servico=cod_svc,
            descricao=descricao,
            valor=Decimal(str(valor)).quantize(Decimal('0.01')),
            impostos=impostos_dict,
            snapshot_fiscal=snap_inicial,
            criado_por=user,
        )
        write(m.ReservaNumeracaoFiscal(serie=serie_locked, documento=doc, numero=numero_dps))
        write(m.DetalhesNFSe(
            documento=doc,
            competencia=timezone.localdate(),
            codigo_servico=cod_svc,
            municipio_incidencia=mun_ibge,
            identificador_dps_rps=f'DPS{numero_dps}',
            modo_emissao='NORMAL',
            nota_json=nota_json or {},
        ))
        req_uuid = uuid.uuid4()
        payload_hash = hashlib.sha256(
            json.dumps({'doc': doc.pk, 'num': numero_dps, 'motor': motor_slug}, sort_keys=True).encode()
        ).hexdigest()
        solicitacao = write(m.SolicitacaoFiscal(
            documento=doc,
            request_id=req_uuid,
            operacao='EMITIR',
            solicitante=user,
            payload_hash=payload_hash,
        ))

    if motor_slug in ('NFSE_NUVEM_FISCAL', 'NFSE_FOCUS_NFE'):
        from fiscal.motors.nfse_gateway import MotorNFSeGateway
        motor_inst = MotorNFSeGateway(provedor=motor_slug, ambiente=amb, cliente=cliente_gateway)
        res = motor_inst.emitir(solicitacao, user=user, anexar_documentos=True)
    else:
        from fiscal.motors.nfse_adn import MotorNFSeADN
        motor_inst = MotorNFSeADN(cliente_adn=cliente_adn, ambiente=amb)
        res = motor_inst.emitir(
            solicitacao,
            chave_privada=chave_privada,
            certificado=certificado,
            user=user,
            anexar_documentos=True,
        )

    with transaction.atomic():
        locked = m.DocumentoFiscal.objects.select_for_update().get(pk=doc.pk)
        old_status = locked.status
        det = getattr(locked, 'detalhesnfse', None)

        if res['status'] == 'REJEITADA':
            locked.status = 'REJEITADA'
            write(locked)
            write(m.EventoFiscal(documento=locked, solicitacao=solicitacao, usuario=user, evento='NFSE_REJEITADA', anterior=old_status, posterior='REJEITADA'))
            erros_msg = '; '.join(str(e) for e in (res.get('erros') or [res.get('mensagem') or 'Rejeição na prefeitura/ADN']))
            audit(user, 'FISCAL_NFSE_REJEITADA', locked, {'motor': motor_slug, 'erro': erros_msg[:200]})
            raise ValidationError(erros_msg)

        locked.status = res['status']
        if res.get('chave'):
            locked.chave = str(res['chave'])[:80]
        if res.get('protocolo'):
            locked.protocolo = str(res['protocolo'])[:150]
        if res.get('numero_nfse'):
            locked.numero = str(res['numero_nfse'])[:30]
        if res['status'] == 'AUTORIZADA':
            locked.autorizado_em = timezone.now()
        write(locked)

        if det is not None:
            nj = dict(det.nota_json or {})
            nj['gateway'] = {
                'provedor': motor_slug,
                'id_externo': res.get('id_externo') or '',
                'codigo_verificacao': res.get('codigo_verificacao') or '',
                'numero_dps': str(numero_dps),
            }
            if res.get('chave'):
                det.identificador_dps_rps = str(res['chave'])[:80]
            det.nota_json = nj
            det._service_write = True
            det.save()

        solicitacao.estado = 'CONCLUIDA'
        write(solicitacao)
        write(m.EventoFiscal(
            documento=locked,
            solicitacao=solicitacao,
            usuario=user,
            evento='NFSE_AUTORIZADA' if locked.status == 'AUTORIZADA' else 'NFSE_ENVIADA',
            anterior=old_status,
            posterior=locked.status,
        ))
        audit(user, 'FISCAL_NFSE_EMITIDA', locked, {'motor': motor_slug, 'status': locked.status, 'numero': locked.numero})

    return {
        'documento': locked,
        'status': locked.status,
        'chave': locked.chave,
        'protocolo': locked.protocolo,
        'numero': locked.numero,
        'motor': motor_slug,
        'danfse_pdf': res.get('danfse_pdf', b''),
        'nota_json': nota_json,
    }


@transaction.atomic
def consultar_nfse_universal(user, documento_id: int, *, cliente_gateway=None, cliente_adn=None) -> dict[str, Any]:
    require(user, 'fiscal_consultar')
    doc = m.DocumentoFiscal.objects.select_for_update().select_related('configuracao_fiscal', 'detalhesnfse').get(
        pk=documento_id, tipo='NFSE'
    )
    motor_slug = (doc.configuracao_fiscal.motor if doc.configuracao_fiscal else '') or (doc.snapshot_fiscal or {}).get('motor_nfse') or 'NFSE_ADN'
    if motor_slug in ('NFSE_NUVEM_FISCAL', 'NFSE_FOCUS_NFE'):
        from fiscal.motors.nfse_gateway import MotorNFSeGateway
        res = MotorNFSeGateway(provedor=motor_slug, ambiente=doc.ambiente, cliente=cliente_gateway).consultar_documento(doc, user=user)
    else:
        from fiscal.motors.nfse_adn import MotorNFSeADN
        res = MotorNFSeADN(cliente_adn=cliente_adn, ambiente=doc.ambiente).consultar_documento(doc, user=user)
    audit(user, 'FISCAL_NFSE_CONSULTA', doc, {'motor': motor_slug, 'status': doc.status})
    return res


@transaction.atomic
def cancelar_nfse_universal(
    user,
    documento_id: int,
    justificativa: str,
    *,
    cliente_gateway=None,
    cliente_adn=None,
    chave_privada=None,
    certificado=None,
) -> dict[str, Any]:
    require(user, 'fiscal_cancelar')
    doc = m.DocumentoFiscal.objects.select_for_update().select_related('configuracao_fiscal', 'detalhesnfse').get(
        pk=documento_id, tipo='NFSE'
    )
    if doc.status != 'AUTORIZADA':
        raise ValidationError('Somente NFS-e com status AUTORIZADA podem ser canceladas.')

    motor_slug = (doc.configuracao_fiscal.motor if doc.configuracao_fiscal else '') or (doc.snapshot_fiscal or {}).get('motor_nfse') or 'NFSE_ADN'
    if motor_slug in ('NFSE_NUVEM_FISCAL', 'NFSE_FOCUS_NFE'):
        from fiscal.motors.nfse_gateway import MotorNFSeGateway
        res = MotorNFSeGateway(provedor=motor_slug, ambiente=doc.ambiente, cliente=cliente_gateway).cancelar_documento(
            doc, justificativa, user=user
        )
    else:
        from fiscal.motors.nfse_adn import MotorNFSeADN
        res = MotorNFSeADN(cliente_adn=cliente_adn, ambiente=doc.ambiente).cancelar_documento(
            doc, justificativa, user=user, chave_privada=chave_privada, certificado=certificado
        )

    old_status = doc.status
    doc.status = 'CANCELADA'
    if res.get('protocolo'):
        doc.protocolo = str(res['protocolo'])[:150]
    write(doc)

    if res.get('xml_evento'):
        from fiscal.nfse.utils import anexar_artefatos_nfse
        anexar_artefatos_nfse(doc, user, xml_bytes=res['xml_evento'], prefixo_titulo='NFS-e Cancelamento')

    write(m.EventoFiscal(
        documento=doc,
        usuario=user,
        evento='NFSE_CANCELADA',
        anterior=old_status,
        posterior='CANCELADA',
    ))
    audit(user, 'FISCAL_NFSE_CANCELADA', doc, {'motor': motor_slug, 'justificativa': justificativa[:150], 'protocolo': doc.protocolo})
    return res
