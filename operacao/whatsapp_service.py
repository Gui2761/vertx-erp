"""Serviços de integração multitenant com a Meta WhatsApp Business Cloud API."""
from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import mimetypes
import secrets
import urllib.error
import urllib.request
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from cryptography.fernet import InvalidToken
from fiscal.nfce.cert_vault import _derive_tenant_fernet
from gestao.services import audit, write
from platform_core.context import current_organization, tenant_context
from platform_core.modules import require_capability

from .realtime import emit_realtime_event
from .whatsapp_models import ConfiguracaoWhatsApp, WhatsAppConversa, WhatsAppMensagem

META_GRAPH_BASE = 'https://graph.facebook.com/v21.0'
INBOX_ROLES = ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'PLANEJADOR', 'ATENDIMENTO')
MAX_WHATSAPP_MEDIA_BYTES = 16 * 1024 * 1024


def _encrypt_secret(org, plaintext: str) -> str:
    raw = (plaintext or '').strip()
    if not raw:
        return ''
    return _derive_tenant_fernet(org).encrypt(raw.encode('utf-8')).decode('ascii')


def _decrypt_secret(org, ciphertext: str) -> str:
    if not ciphertext:
        return ''
    try:
        return _derive_tenant_fernet(org).decrypt(ciphertext.encode('ascii')).decode('utf-8')
    except InvalidToken as exc:
        raise ValidationError('Credencial WhatsApp cifrada inválida ou corrompida; salve o token novamente.') from exc


def mask_secret(org, ciphertext: str) -> str:
    if not ciphertext:
        return ''
    try:
        plain = _decrypt_secret(org, ciphertext)
    except ValidationError:
        return 'Configurado (revalidar)'
    if len(plain) <= 6:
        return '••••'
    return f'{plain[:4]}••••{plain[-4:]}'


def normalize_wa_digits(raw: str) -> str:
    return ''.join(ch for ch in (raw or '') if ch.isdigit())


def _meta_request(
    method: str,
    path: str,
    access_token: str,
    *,
    json_payload: dict[str, Any] | None = None,
    multipart_fields: dict[str, str] | None = None,
    multipart_file: tuple[str, bytes, str] | None = None,
    timeout: int = 12,
) -> tuple[int, dict[str, Any]]:
    url = f'{META_GRAPH_BASE}/{path.lstrip("/")}'
    headers = {'Authorization': f'Bearer {access_token}'}
    body: bytes | None = None
    if multipart_file is not None:
        boundary = f'----vertyx-{secrets.token_hex(12)}'
        chunks: list[bytes] = []
        for k, v in (multipart_fields or {}).items():
            chunks.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode('utf-8')
            )
        fname, fbytes, fmime = multipart_file
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{fname}"\r\n'
            f'Content-Type: {fmime}\r\n\r\n'.encode('utf-8')
            + fbytes
            + b'\r\n'
        )
        chunks.append(f'--{boundary}--\r\n'.encode('utf-8'))
        body = b''.join(chunks)
        headers['Content-Type'] = f'multipart/form-data; boundary={boundary}'
    elif json_payload is not None:
        body = json.dumps(json_payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'

    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8') or '{}'
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as err:
        raw = err.read().decode('utf-8', errors='replace') or '{}'
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {'error': {'message': raw[:300]}}
        return err.code, data
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 503, {'error': {'code': 'NETWORK', 'message': f'Falha de conexão com Meta Cloud API: {exc}'}}


def _extract_meta_error(data: dict[str, Any], status_code: int) -> tuple[str, str]:
    err = data.get('error') or {}
    code = str(err.get('code') or status_code or 'META_ERROR')[:40]
    msg = str(err.get('error_user_msg') or err.get('message') or f'Erro HTTP {status_code} na Meta Cloud API')
    return code, msg[:500]


@transaction.atomic
def salvar_configuracao_whatsapp(user, form_data: dict[str, Any]) -> ConfiguracaoWhatsApp:
    require_capability(user, 'config_empresa')
    org = current_organization()
    cfg, _ = ConfiguracaoWhatsApp.objects.select_for_update(of=('self',)).get_or_create(organization=org)
    cfg.ativo = bool(form_data.get('ativo'))
    cfg.waba_id = (form_data.get('waba_id') or '').strip()
    cfg.phone_number_id = (form_data.get('phone_number_id') or '').strip()
    cfg.numero_exibicao = (form_data.get('numero_exibicao') or '').strip()
    cfg.nome_exibicao = (form_data.get('nome_exibicao') or '').strip()
    verify_token = (form_data.get('verify_token') or '').strip()
    if verify_token:
        cfg.verify_token = verify_token
    elif not cfg.verify_token:
        cfg.verify_token = secrets.token_urlsafe(24)

    new_token = (form_data.get('access_token') or '').strip()
    if new_token:
        cfg.access_token_cifrado = _encrypt_secret(org, new_token)

    new_secret = (form_data.get('app_secret') or '').strip()
    if new_secret:
        cfg.app_secret_cifrado = _encrypt_secret(org, new_secret)

    if cfg.ativo and (not cfg.phone_number_id or not cfg.access_token_cifrado):
        raise ValidationError('Para ativar o WhatsApp Cloud API, informe o Phone Number ID e o Access Token da Meta.')

    if cfg.phone_number_id and cfg.access_token_cifrado:
        if cfg.status_conexao == 'NAO_CONFIGURADO':
            cfg.status_conexao = 'PENDENTE_VERIFICACAO'
    else:
        cfg.status_conexao = 'NAO_CONFIGURADO'
        cfg.verificado_em = None

    cfg.atualizado_por = user
    write(cfg)
    audit(
        user,
        'WHATSAPP_CONFIG_SALVA',
        cfg,
        {
            'ativo': cfg.ativo,
            'phone_number_id': cfg.phone_number_id,
            'numero_exibicao': cfg.numero_exibicao,
            'status': cfg.status_conexao,
        },
    )
    return cfg


@transaction.atomic
def verificar_conexao_whatsapp(user) -> ConfiguracaoWhatsApp:
    require_capability(user, 'config_empresa')
    org = current_organization()
    cfg = ConfiguracaoWhatsApp.objects.select_for_update(of=('self',)).filter(organization=org).first()
    if cfg is None or not cfg.phone_number_id or not cfg.access_token_cifrado:
        raise ValidationError('Configure Phone Number ID e Access Token antes de verificar a conexão.')

    token = _decrypt_secret(org, cfg.access_token_cifrado)
    status_code, data = _meta_request(
        'GET',
        f'{cfg.phone_number_id}?fields=id,display_phone_number,verified_name,quality_rating',
        token,
    )
    if 200 <= status_code < 300:
        if data.get('display_phone_number'):
            cfg.numero_exibicao = data['display_phone_number'][:30]
        if data.get('verified_name'):
            cfg.nome_exibicao = data['verified_name'][:150]
        cfg.status_conexao = 'CONECTADO'
        cfg.ultimo_erro = ''
        cfg.verificado_em = timezone.now()
    else:
        err_code, err_msg = _extract_meta_error(data, status_code)
        cfg.status_conexao = 'ERRO'
        cfg.ultimo_erro = f'[{err_code}] {err_msg}'
    cfg.atualizado_por = user
    write(cfg)
    audit(user, 'WHATSAPP_CONEXAO_VERIFICADA', cfg, {'status': cfg.status_conexao, 'erro': cfg.ultimo_erro})
    return cfg


@transaction.atomic
def enviar_mensagem_whatsapp(
    user,
    conversa_id: int,
    *,
    texto: str = '',
    template_nome: str = '',
    template_idioma: str = 'pt_BR',
    template_parametros: list[str] | None = None,
    anexo: UploadedFile | None = None,
) -> WhatsAppMensagem:
    require_capability(user, 'whatsapp_atendimento')
    conversa = (
        WhatsAppConversa.objects.select_for_update(of=('self',))
        .select_related('configuracao')
        .get(pk=conversa_id)
    )
    cfg = conversa.configuracao
    org = cfg.organization
    if not cfg.ativo or not cfg.phone_number_id or not cfg.access_token_cifrado:
        raise ValidationError('Número WhatsApp da organização não está ativo ou conectado.')

    clean_text = (texto or '').strip()
    clean_template = (template_nome or '').strip()
    if not clean_text and not clean_template and anexo is None:
        raise ValidationError('Informe o texto, anexo ou um template aprovado pela Meta.')

    if len(clean_text) > 4096:
        raise ValidationError('A Meta Cloud API limita mensagens de texto a 4.096 caracteres.')

    if not clean_template and not conversa.janela_24h_aberta:
        raise ValidationError(
            'Janela de 24h da Meta encerrada para esta conversa. Utilize um template aprovado pela Meta para iniciar/retomar o contato.'
        )

    token = _decrypt_secret(org, cfg.access_token_cifrado)
    now = timezone.now()

    if anexo is not None:
        if anexo.size > MAX_WHATSAPP_MEDIA_BYTES:
            raise ValidationError('Anexo excede o limite de 16 MB suportado para envio no WhatsApp.')
        fname = anexo.name or 'anexo'
        fmime = getattr(anexo, 'content_type', '') or mimetypes.guess_type(fname)[0] or 'application/octet-stream'
        raw_bytes = anexo.read()
        anexo.seek(0)
        up_code, up_data = _meta_request(
            'POST',
            f'{cfg.phone_number_id}/media',
            token,
            multipart_fields={'messaging_product': 'whatsapp', 'type': fmime},
            multipart_file=(fname, raw_bytes, fmime),
        )
        msg_type = 'IMAGEM' if fmime.startswith('image/') else ('AUDIO' if fmime.startswith('audio/') else ('VIDEO' if fmime.startswith('video/') else 'DOCUMENTO'))
        meta_kind = {'IMAGEM': 'image', 'AUDIO': 'audio', 'VIDEO': 'video', 'DOCUMENTO': 'document'}[msg_type]
        if 200 <= up_code < 300 and up_data.get('id'):
            media_id = up_data['id']
            payload: dict[str, Any] = {
                'messaging_product': 'whatsapp',
                'to': conversa.wa_id,
                'type': meta_kind,
                meta_kind: {'id': media_id, **({'caption': clean_text[:1024]} if clean_text and meta_kind in ('image', 'document', 'video') else {})},
            }
            if meta_kind == 'document':
                payload[meta_kind]['filename'] = fname
            status_code, resp_data = _meta_request('POST', f'{cfg.phone_number_id}/messages', token, json_payload=payload)
        else:
            media_id = ''
            status_code, resp_data = up_code, up_data

        ok = 200 <= status_code < 300 and bool((resp_data.get('messages') or [{}])[0].get('id'))
        err_code, err_msg = ('', '') if ok else _extract_meta_error(resp_data, status_code)
        msg = write(
            WhatsAppMensagem(
                organization=org,
                conversa=conversa,
                direcao='SAIDA',
                tipo=msg_type,
                wamid=((resp_data.get('messages') or [{}])[0].get('id') or '') if ok else '',
                conteudo=clean_text,
                anexo_arquivo=anexo,
                anexo_nome=fname[:200],
                anexo_mime=fmime[:100],
                meta_media_id=media_id,
                status_entrega='ENVIADA' if ok else 'FALHA',
                erro_codigo=err_code,
                erro_mensagem=err_msg,
                enviada_por=user,
                timestamp_meta=now,
            )
        )
    elif clean_template:
        params = [str(p).strip() for p in (template_parametros or []) if str(p).strip()]
        template_obj: dict[str, Any] = {
            'name': clean_template,
            'language': {'code': (template_idioma or 'pt_BR').strip()},
        }
        if params:
            template_obj['components'] = [
                {'type': 'body', 'parameters': [{'type': 'text', 'text': val} for val in params]}
            ]
        payload = {
            'messaging_product': 'whatsapp',
            'to': conversa.wa_id,
            'type': 'template',
            'template': template_obj,
        }
        status_code, resp_data = _meta_request('POST', f'{cfg.phone_number_id}/messages', token, json_payload=payload)
        ok = 200 <= status_code < 300 and bool((resp_data.get('messages') or [{}])[0].get('id'))
        err_code, err_msg = ('', '') if ok else _extract_meta_error(resp_data, status_code)
        msg = write(
            WhatsAppMensagem(
                organization=org,
                conversa=conversa,
                direcao='SAIDA',
                tipo='TEMPLATE',
                wamid=((resp_data.get('messages') or [{}])[0].get('id') or '') if ok else '',
                conteudo=clean_text or f'[Template Meta: {clean_template}]',
                template_nome=clean_template,
                template_idioma=(template_idioma or 'pt_BR').strip(),
                template_parametros=params,
                status_entrega='ENVIADA' if ok else 'FALHA',
                erro_codigo=err_code,
                erro_mensagem=err_msg,
                enviada_por=user,
                timestamp_meta=now,
            )
        )
    else:
        payload = {
            'messaging_product': 'whatsapp',
            'to': conversa.wa_id,
            'type': 'text',
            'text': {'preview_url': False, 'body': clean_text},
        }
        status_code, resp_data = _meta_request('POST', f'{cfg.phone_number_id}/messages', token, json_payload=payload)
        ok = 200 <= status_code < 300 and bool((resp_data.get('messages') or [{}])[0].get('id'))
        err_code, err_msg = ('', '') if ok else _extract_meta_error(resp_data, status_code)
        msg = write(
            WhatsAppMensagem(
                organization=org,
                conversa=conversa,
                direcao='SAIDA',
                tipo='TEXTO',
                wamid=((resp_data.get('messages') or [{}])[0].get('id') or '') if ok else '',
                conteudo=clean_text,
                status_entrega='ENVIADA' if ok else 'FALHA',
                erro_codigo=err_code,
                erro_mensagem=err_msg,
                enviada_por=user,
                timestamp_meta=now,
            )
        )

    conversa.ultima_mensagem_em = now
    conversa.nao_lidas = 0
    if conversa.status == 'ABERTA':
        conversa.status = 'EM_ATENDIMENTO'
    if not conversa.atribuido_para_id:
        conversa.atribuido_para = user
    write(conversa)
    audit(user, 'WHATSAPP_MENSAGEM_ENVIADA', msg, {'conversa': conversa.pk, 'status': msg.status_entrega, 'erro': msg.erro_mensagem})
    return msg


@transaction.atomic
def obter_ou_criar_conversa(
    user,
    *,
    cliente=None,
    wa_id: str = '',
    contato_nome: str = '',
    chamado=None,
    ordem=None,
) -> WhatsAppConversa:
    require_capability(user, 'whatsapp_atendimento')
    org = current_organization()
    cfg = ConfiguracaoWhatsApp.objects.filter(organization=org, ativo=True).first()
    if cfg is None:
        raise ValidationError('Ative a integração WhatsApp Cloud API em Configurações → WhatsApp antes de iniciar conversas.')
    raw_digits = normalize_wa_digits(wa_id)
    if not raw_digits and cliente is not None:
        raw_digits = normalize_wa_digits(cliente.whatsapp or cliente.telefone)
    if len(raw_digits) < 8:
        raise ValidationError('Informe um número WhatsApp válido com DDI + DDD (ex.: 5579999999999).')
    if not contato_nome and cliente is not None:
        contato_nome = cliente.nome_razao_social
    conversa = (
        WhatsAppConversa.objects.select_for_update(of=('self',))
        .filter(organization=org, configuracao=cfg, wa_id=raw_digits)
        .first()
    )
    if conversa is None:
        conversa = write(
            WhatsAppConversa(
                organization=org,
                configuracao=cfg,
                wa_id=raw_digits,
                contato_nome=(contato_nome or '')[:160],
                contato_telefone=f'+{raw_digits}',
                cliente=cliente,
                chamado=chamado,
                ordem=ordem,
                status='ABERTA',
                atribuido_para=user,
            )
        )
    else:
        changed = False
        if cliente and not conversa.cliente_id:
            conversa.cliente = cliente
            changed = True
        if chamado and not conversa.chamado_id:
            conversa.chamado = chamado
            changed = True
        if ordem and not conversa.ordem_id:
            conversa.ordem = ordem
            changed = True
        if changed:
            write(conversa)
    return conversa


@transaction.atomic
def atualizar_atendimento_conversa(
    user,
    conversa_id: int,
    *,
    atribuido_para=None,
    status: str | None = None,
    cliente=None,
    chamado=None,
    ordem=None,
    atualizar_atribuicao: bool = False,
    atualizar_vinculos: bool = False,
) -> WhatsAppConversa:
    require_capability(user, 'whatsapp_atendimento')
    conversa = WhatsAppConversa.objects.select_for_update(of=('self',)).get(pk=conversa_id)
    if atualizar_atribuicao:
        conversa.atribuido_para = atribuido_para
        if status in dict(WhatsAppConversa.STATUS_CHOICES):
            conversa.status = status
    if atualizar_vinculos:
        conversa.cliente = cliente
        conversa.chamado = chamado
        conversa.ordem = ordem
    write(conversa)
    audit(
        user,
        'WHATSAPP_CONVERSA_ATUALIZADA',
        conversa,
        {
            'status': conversa.status,
            'atribuido_para': conversa.atribuido_para_id,
            'cliente': conversa.cliente_id,
            'chamado': conversa.chamado_id,
            'ordem': conversa.ordem_id,
        },
    )
    return conversa


def verificar_webhook_meta(mode: str | None, verify_token: str | None, challenge: str | None) -> str | None:
    if mode != 'subscribe' or not verify_token or challenge is None:
        return None
    for cfg in ConfiguracaoWhatsApp._base_manager.exclude(verify_token=''):
        if hmac.compare_digest(cfg.verify_token, verify_token):
            return challenge
    return None


def _validar_assinatura_webhook(org, app_secret_cifrado: str, raw_body: bytes, signature_header: str) -> None:
    secret_plain = ''
    if app_secret_cifrado:
        secret_plain = _decrypt_secret(org, app_secret_cifrado)
    elif getattr(settings, 'META_WHATSAPP_APP_SECRET', ''):
        secret_plain = settings.META_WHATSAPP_APP_SECRET
    if not secret_plain:
        return
    expected = 'sha256=' + hmac.new(secret_plain.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    if not signature_header or not hmac.compare_digest(expected, signature_header.strip()):
        raise PermissionDenied('Assinatura HMAC X-Hub-Signature-256 inválida.')


def _ts_from_meta(raw_ts: Any) -> datetime.datetime:
    try:
        return datetime.datetime.fromtimestamp(int(raw_ts), tz=datetime.timezone.utc)
    except (ValueError, TypeError):
        return timezone.now()


def processar_webhook_meta(raw_body: bytes, signature_header: str = '') -> dict[str, int]:
    """Processa payloads oficiais da Meta Cloud API roteando cada mudança pela posse do phone_number_id."""
    try:
        payload = json.loads(raw_body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError('Payload JSON inválido.') from exc

    processed_messages = 0
    processed_statuses = 0

    for entry in payload.get('entry') or []:
        for change in entry.get('changes') or []:
            if change.get('field') != 'messages':
                continue
            value = change.get('value') or {}
            metadata = value.get('metadata') or {}
            phone_number_id = str(metadata.get('phone_number_id') or '').strip()
            if not phone_number_id:
                continue

            cfg = (
                ConfiguracaoWhatsApp._base_manager.select_related('organization')
                .filter(phone_number_id=phone_number_id, ativo=True)
                .first()
            )
            if cfg is None:
                continue

            org = cfg.organization
            _validar_assinatura_webhook(org, cfg.app_secret_cifrado, raw_body, signature_header)

            contacts_map = {
                str(c.get('wa_id') or ''): ((c.get('profile') or {}).get('name') or '')
                for c in (value.get('contacts') or [])
                if c.get('wa_id')
            }

            with tenant_context(org):
                with transaction.atomic():
                    if cfg.status_conexao != 'CONECTADO':
                        cfg.status_conexao = 'CONECTADO'
                        cfg.verificado_em = cfg.verificado_em or timezone.now()
                        cfg.ultimo_erro = ''
                        write(cfg)

                    from clientes.models import Cliente

                    for raw_msg in value.get('messages') or []:
                        wa_id = normalize_wa_digits(str(raw_msg.get('from') or ''))
                        wamid = str(raw_msg.get('id') or '').strip()
                        if not wa_id:
                            continue
                        if wamid and WhatsAppMensagem.objects.filter(organization=org, wamid=wamid).exists():
                            continue

                        conversa = (
                            WhatsAppConversa.objects.select_for_update(of=('self',))
                            .filter(organization=org, configuracao=cfg, wa_id=wa_id)
                            .first()
                        )
                        contact_name = (contacts_map.get(str(raw_msg.get('from') or '')) or contacts_map.get(wa_id) or '')[:160]
                        msg_ts = _ts_from_meta(raw_msg.get('timestamp'))
                        if conversa is None:
                            matched_client = None
                            if len(wa_id) >= 8:
                                tail = wa_id[-8:]
                                candidates = list(
                                    Cliente.objects.filter(
                                        Q(whatsapp__icontains=tail) | Q(telefone__icontains=tail),
                                        ativo=True,
                                    )[:2]
                                )
                                if len(candidates) == 1:
                                    matched_client = candidates[0]
                            conversa = write(
                                WhatsAppConversa(
                                    organization=org,
                                    configuracao=cfg,
                                    wa_id=wa_id,
                                    contato_nome=contact_name,
                                    contato_telefone=f'+{wa_id}',
                                    cliente=matched_client,
                                    status='ABERTA',
                                    ultima_mensagem_cliente_em=msg_ts,
                                    ultima_mensagem_em=msg_ts,
                                    nao_lidas=1,
                                )
                            )
                        else:
                            if contact_name and not conversa.contato_nome:
                                conversa.contato_nome = contact_name
                            if not conversa.ultima_mensagem_cliente_em or msg_ts >= conversa.ultima_mensagem_cliente_em:
                                conversa.ultima_mensagem_cliente_em = msg_ts
                            conversa.ultima_mensagem_em = msg_ts
                            conversa.nao_lidas = (conversa.nao_lidas or 0) + 1
                            if conversa.status == 'RESOLVIDA':
                                conversa.status = 'ABERTA'
                            write(conversa)

                        raw_type = str(raw_msg.get('type') or 'text').lower()
                        type_map = {
                            'text': 'TEXTO',
                            'image': 'IMAGEM',
                            'document': 'DOCUMENTO',
                            'audio': 'AUDIO',
                            'video': 'VIDEO',
                        }
                        kind = type_map.get(raw_type, 'TEXTO')
                        body_text = ''
                        media_id = ''
                        anexo_nome = ''
                        anexo_mime = ''
                        if raw_type == 'text':
                            body_text = str((raw_msg.get('text') or {}).get('body') or '')
                        elif raw_type in ('image', 'document', 'audio', 'video'):
                            media_obj = raw_msg.get(raw_type) or {}
                            media_id = str(media_obj.get('id') or '')[:120]
                            anexo_nome = str(media_obj.get('filename') or f'{raw_type}-{media_id[:8]}')[:200]
                            anexo_mime = str(media_obj.get('mime_type') or '')[:100]
                            body_text = str(media_obj.get('caption') or '')
                        elif raw_type == 'button':
                            body_text = str((raw_msg.get('button') or {}).get('text') or '')
                        elif raw_type == 'interactive':
                            inter = raw_msg.get('interactive') or {}
                            reply = inter.get('button_reply') or inter.get('list_reply') or {}
                            body_text = str(reply.get('title') or reply.get('id') or '')

                        write(
                            WhatsAppMensagem(
                                organization=org,
                                conversa=conversa,
                                direcao='ENTRADA',
                                tipo=kind,
                                wamid=wamid,
                                conteudo=body_text,
                                anexo_nome=anexo_nome,
                                anexo_mime=anexo_mime,
                                meta_media_id=media_id,
                                status_entrega='RECEBIDA',
                                timestamp_meta=msg_ts,
                            )
                        )
                        processed_messages += 1
                        emit_realtime_event(
                            organization=org,
                            dedup_key=f'wa-in:{wamid or conversa.pk}:{msg_ts.timestamp()}',
                            event_type='whatsapp.mensagem',
                            title=f'WhatsApp · {conversa}',
                            message=(body_text or f'[{kind}]')[:140],
                            link=f'/atendimento/whatsapp/?conversa={conversa.pk}',
                            chamado_id=conversa.chamado_id,
                            ordem_id=conversa.ordem_id,
                            target_roles=list(INBOX_ROLES),
                        )

                    status_map = {
                        'sent': 'ENVIADA',
                        'delivered': 'ENTREGUE',
                        'read': 'LIDA',
                        'failed': 'FALHA',
                    }
                    for st in value.get('statuses') or []:
                        st_wamid = str(st.get('id') or '').strip()
                        st_raw = str(st.get('status') or '').lower()
                        mapped = status_map.get(st_raw)
                        if not st_wamid or not mapped:
                            continue
                        msg = (
                            WhatsAppMensagem.objects.select_for_update(of=('self',))
                            .filter(organization=org, wamid=st_wamid)
                            .first()
                        )
                        if msg is None:
                            continue
                        msg.status_entrega = mapped
                        errors = st.get('errors') or []
                        if mapped == 'FALHA' and errors:
                            first_err = errors[0]
                            msg.erro_codigo = str(first_err.get('code') or '')[:40]
                            err_detail = first_err.get('error_data', {}).get('details') or first_err.get('message') or first_err.get('title') or ''
                            msg.erro_mensagem = f"{first_err.get('title', 'Falha de entrega')}: {err_detail}".strip(': ')[:500]
                        write(msg)
                        processed_statuses += 1

    return {'messages': processed_messages, 'statuses': processed_statuses}
