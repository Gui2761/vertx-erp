"""Utilitários de busca normalizada (case-insensitive e accent-insensitive) para PostgreSQL e SQLite.

Permite encontrar 'Luva látex' pesquisando 'luva latex' (ou vice-versa) diretamente no banco
sem exigir extensão superuser `unaccent` no PostgreSQL, preservando paginação rápida em grandes catálogos.
"""
from __future__ import annotations

import unicodedata
from django.db import connection
from django.db.models import CharField, F, Func, Q, TextField, Value
from django.db.models.functions import Lower

_ACCENTED = 'áàâãäåéèêëíìîïóòôõöúùûüçñýÿÁÀÂÃÄÅÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇÑÝŸ'
_UNACCENTED = 'aaaaaaeeeeiiiiooooouuuucnyyaaaaaaeeeeiiiiooooouuuucnyy'


def normalize_search_text(text: str) -> str:
    """Remove acentos/diacríticos e converte para minúsculas."""
    if not text:
        return ''
    nfkd = unicodedata.normalize('NFKD', str(text))
    stripped = ''.join(ch for ch in nfkd if not unicodedata.combining(ch))
    return ' '.join(stripped.lower().split())


def sql_unaccent_expr(field_name: str):
    """Expressão SQL compatível com PostgreSQL (`TRANSLATE(LOWER(col), ...)`) sem extensão extra."""
    return Func(
        Lower(F(field_name)),
        Value(_ACCENTED),
        Value(_UNACCENTED),
        function='TRANSLATE',
        output_field=TextField(),
    )


def filter_unaccent(queryset, raw_query: str, text_fields: list[str] | tuple[str, ...], exact_or_raw_fields: list[str] | tuple[str, ...] = ()):
    """Filtra `queryset` ignorando acentos e caixa em `text_fields` + correspondência em `exact_or_raw_fields`.

    Suporta múltiplos termos (ex.: 'luva latex' encontra 'LUVA DE PROCEDIMENTO LÁTEX'):
    cada palavra normalizada deve aparecer em pelo menos um dos campos pesquisados,
    ou a string bruta corresponder exatamente a códigos/GTIN/SKU.
    """
    raw = (raw_query or '').strip()
    if not raw:
        return queryset

    norm_full = normalize_search_text(raw)
    tokens = [t for t in norm_full.split(' ') if t]
    if not tokens:
        return queryset

    vendor = connection.vendor
    if vendor == 'postgresql':
        annotations = {}
        alias_names = []
        for idx, field in enumerate(text_fields):
            # Apenas campos diretos ou FKs simples sem ManyToMany duplicado na anotação se possível
            alias = f'_unacc_{idx}'
            annotations[alias] = sql_unaccent_expr(field)
            alias_names.append(alias)

        qs = queryset.annotate(**annotations)

        # Todos os tokens devem casar em algum dos campos normalizados (AND entre palavras, OR entre campos)
        token_q = Q()
        for tok in tokens:
            per_tok = Q()
            for alias in alias_names:
                per_tok |= Q(**{f'{alias}__contains': tok})
            for raw_field in text_fields:
                per_tok |= Q(**{f'{raw_field}__icontains': tok})
            token_q &= per_tok

        # OU casamento direto por código de barras / GTIN / código alternativo
        code_q = Q()
        for cfield in exact_or_raw_fields:
            code_q |= Q(**{f'{cfield}__icontains': raw})

        return qs.filter(token_q | code_q if exact_or_raw_fields else token_q)

    # Fallback SQLite / outros bancos (testes locais): combina busca original + normalizada
    combined_q = Q()
    for tok in tokens:
        per_tok = Q()
        variants = {tok}
        # Gera variantes comuns em português para SQLite (onde LOWER/LIKE é ASCII)
        for src, dsts in (('a', ('á', 'ã', 'â', 'à')), ('e', ('é', 'ê')), ('i', ('í',)), ('o', ('ó', 'ô', 'õ')), ('u', ('ú',)), ('c', ('ç',))):
            if src in tok:
                for d in dsts:
                    variants.add(tok.replace(src, d, 1))
                    variants.add(tok.replace(src, d.upper(), 1))
        variants.add(tok.upper())
        variants.add(tok.capitalize())
        for v in variants:
            for field in text_fields:
                per_tok |= Q(**{f'{field}__icontains': v})
        combined_q &= per_tok

    code_q = Q()
    for cfield in exact_or_raw_fields:
        code_q |= Q(**{f'{cfield}__icontains': raw})

    return queryset.filter(combined_q | code_q if exact_or_raw_fields else combined_q)
