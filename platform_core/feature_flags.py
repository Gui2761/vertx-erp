"""Motor de avaliação de Feature Flags multi-tenant com cache curto e kill-switch sem redeploy."""
from __future__ import annotations

import zlib
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError
from django.db.models.signals import m2m_changed, post_delete, post_save

from .context import current_organization

_FLAG_CACHE_PREFIX = 'vertyx:ff:v1'
_FLAG_CACHE_TTL_SECONDS = 5


def _cache_key(flag_key: str) -> str:
    env_name = getattr(settings, 'VERTYX_ENV', 'producao')
    return f'{_FLAG_CACHE_PREFIX}:{env_name}:{flag_key}'


def invalidate_feature_flag_cache(flag_key: str | None = None) -> None:
    if flag_key:
        try:
            cache.delete(_cache_key(flag_key))
        except Exception:
            pass
        return
    try:
        from .models import FeatureFlag
        for key in FeatureFlag.objects.values_list('chave', flat=True):
            cache.delete(_cache_key(key))
    except Exception:
        pass


def _on_flag_change(sender, instance=None, **kwargs):
    chave = getattr(instance, 'chave', None)
    invalidate_feature_flag_cache(chave)


def register_feature_flag_signals() -> None:
    from .models import FeatureFlag
    post_save.connect(_on_flag_change, sender=FeatureFlag, dispatch_uid='vertyx_ff_save')
    post_delete.connect(_on_flag_change, sender=FeatureFlag, dispatch_uid='vertyx_ff_delete')
    for m2m_field in (
        FeatureFlag.empresas_incluidas.through,
        FeatureFlag.empresas_excluidas.through,
        FeatureFlag.filiais_incluidas.through,
        FeatureFlag.planos_incluidos.through,
        FeatureFlag.usuarios_incluidos.through,
    ):
        m2m_changed.connect(_on_flag_change, sender=m2m_field, dispatch_uid=f'vertyx_ff_m2m_{m2m_field._meta.model_name}')


def _load_flag_snapshot(flag_key: str) -> dict[str, Any] | None:
    ckey = _cache_key(flag_key)
    try:
        cached = cache.get(ckey)
        if cached is not None:
            return None if cached == '__MISSING__' else cached
    except Exception:
        cached = None

    try:
        from .models import FeatureFlag
        flag = FeatureFlag.objects.filter(chave=flag_key).first()
    except DatabaseError:
        return None

    if flag is None:
        try:
            cache.set(ckey, '__MISSING__', _FLAG_CACHE_TTL_SECONDS)
        except Exception:
            pass
        return None

    def _m2m_ids(field_name: str) -> set[int]:
        field = FeatureFlag._meta.get_field(field_name)
        src_col = f'{field.m2m_field_name()}_id'
        rel_col = f'{field.m2m_reverse_field_name()}_id'
        return set(field.remote_field.through.objects.filter(**{src_col: flag.pk}).values_list(rel_col, flat=True))

    snapshot = {
        'chave': flag.chave,
        'habilitada_global': bool(flag.habilitada_global),
        'emergencia_desligado': bool(flag.emergencia_desligado),
        'ambientes': list(flag.ambientes or []),
        'percentual_rollout': int(flag.percentual_rollout or 0),
        'empresas_incluidas': _m2m_ids('empresas_incluidas'),
        'empresas_excluidas': _m2m_ids('empresas_excluidas'),
        'filiais_incluidas': _m2m_ids('filiais_incluidas'),
        'planos_incluidos': _m2m_ids('planos_incluidos'),
        'usuarios_incluidos': _m2m_ids('usuarios_incluidos'),
    }
    try:
        cache.set(ckey, snapshot, _FLAG_CACHE_TTL_SECONDS)
    except Exception:
        pass
    return snapshot


def _resolve_plan_id(organization) -> int | None:
    if organization is None:
        return None
    try:
        from .saas_models import AssinaturaSaaS
        sub = AssinaturaSaaS.objects.filter(organization=organization).values_list('plano_id', flat=True).first()
        return int(sub) if sub else None
    except DatabaseError:
        return None


def feature_enabled(
    flag_key: str,
    *,
    user=None,
    organization=None,
    branch=None,
    env: str | None = None,
    default: bool = False,
) -> bool:
    """Avalia uma FeatureFlag com precedência: KillSwitch > Ambiente > Exclusão > Escopo > Rollout Global."""
    snap = _load_flag_snapshot(flag_key)
    if snap is None:
        return bool(default)

    if snap['emergencia_desligado']:
        return False

    active_env = str(env or getattr(settings, 'VERTYX_ENV', 'producao')).strip().lower()
    allowed_envs = snap['ambientes']
    if allowed_envs and active_env not in allowed_envs:
        return False

    org = organization or current_organization()
    org_id = getattr(org, 'pk', None) if org is not None else None
    branch_id = getattr(branch, 'pk', None) if branch is not None else None
    user_id = getattr(user, 'pk', None) if (user is not None and getattr(user, 'is_authenticated', True)) else None

    if org_id is not None and org_id in snap['empresas_excluidas']:
        return False

    # Liberação explícita por escopo granular mesmo antes do rollout global.
    if user_id is not None and user_id in snap['usuarios_incluidos']:
        return True
    if branch_id is not None and branch_id in snap['filiais_incluidas']:
        return True
    if org_id is not None and org_id in snap['empresas_incluidas']:
        return True

    if snap['planos_incluidos'] and org is not None:
        plan_id = _resolve_plan_id(org)
        if plan_id is not None and plan_id in snap['planos_incluidos']:
            return True

    if not snap['habilitada_global']:
        return False

    pct = int(snap['percentual_rollout'])
    if pct >= 100:
        return True
    if pct <= 0:
        return False

    seed = f'{flag_key}:{org_id or 0}:{user_id or 0}'
    bucket = zlib.crc32(seed.encode('utf-8')) % 100
    return bucket < pct


is_feature_enabled = feature_enabled


class _LazyFeatureFlags:
    """Wrapper seguro para acesso em templates via `feature_flags.<chave>` ou dict lookup."""

    def __init__(self, request) -> None:
        self._request = request
        self._local_cache: dict[str, bool] = {}

    def __getitem__(self, key: str) -> bool:
        if key not in self._local_cache:
            user = getattr(self._request, 'user', None)
            org = getattr(self._request, 'organization', None)
            self._local_cache[key] = feature_enabled(key, user=user, organization=org, default=False)
        return self._local_cache[key]

    def __getattr__(self, key: str) -> bool:
        if key.startswith('_'):
            raise AttributeError(key)
        return self[key]


def context(request) -> dict[str, Any]:
    return {
        'feature_flags': _LazyFeatureFlags(request),
        'vertyx_env': getattr(settings, 'VERTYX_ENV', 'producao'),
    }
