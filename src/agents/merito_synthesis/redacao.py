"""L2 PROSA — passe de redacao da justificativa (engine v6).

O motor decide o risco e escreve a frase dele, com o motivo da regra. Este passe conta
os FATOS, sem o nivel. O prompt pede que o texto nao contradiga a frase, e nenhum codigo
confere isso.

Guard runtime (prose_lint): se a saida vaza jargao List-B ou vem sem justificativa, ou se o
texto da tela fala do nivel, vem sem acento ou traz data, 1 retry ecoando os trechos. Sem texto que sirva,
o card volta vazio: o materializer e o dono da falha (o aviso na tela e o card refeito no
proximo cascade).

Espelha agent.classify_merito_synthesis (mesmo provider/temp0/thinking0), mas
prompt menor (sem matriz de decisao) -> mais barato e rapido.
"""

import json
import logging
import re
from typing import Optional

from garantis_shared.llm_models import model_for

from ...providers import create_provider
from ...providers.base import LLMResponse
from ...utils.llm_json import parse_llm_json
from .._utils import MODEL_VARIANT_TEXT
from . import prose_lint
from .prompts import REDACAO_PROMPT_VERSION, build_redacao_prompt
from .schemas import RedacaoCard, RedacaoRequest

logger = logging.getLogger(__name__)

DEFAULT_MODEL = model_for("engine_layer3")  # o engine injeta o model; isto e o fallback
DEFAULT_PROVIDER = "gemini"

_PROSE_FIELDS = (
    "justificativa", "narrativa_executiva", "contribuicao_no_risco",
    "decisao_justificativa_breve", "peca_pivo_motivo",
)


# ── Guard helpers ──────────────────────────────────────────────────────────


# A data na tela sai do movimento do tribunal. A data que o modelo escreve na justificativa ou num fato
# pode ser a de outro movimento do mesmo ato. A data por extenso tambem conta.
_MES = r"(?:janeiro|fevereiro|mar[çc]o|abril|maio|junho|julho|agosto|setembro|outubro|novembro|dezembro)"
_DATA = re.compile(
    rf"\b\d{{1,2}}/\d{{1,2}}/\d{{2,4}}\b|\b\d{{4}}-\d{{2}}-\d{{2}}\b"
    rf"|\b\d{{1,2}}[º°]?\s+de\s+{_MES}\b|\b{_MES}\s+de\s+\d{{4}}\b",
    re.IGNORECASE,
)


def _lint_card(card: Optional[dict]) -> list[tuple[str, str]]:
    """O lint de cada campo de prosa. A tela mostra a justificativa, os fatos da linha do tempo e os
    proximos passos. A resposta sem justificativa, ou que nem e JSON, tambem e defeito."""
    if not card or not (card.get("justificativa") or "").strip():
        return [("sem_texto", "justificativa vazia")]
    fatos = [f.get("fato") for f in card.get("linha_do_tempo") or []]
    tela = [card.get("justificativa"), *fatos, *(card.get("proximos_passos_provaveis") or [])]
    outros = [card.get(f) for f in _PROSE_FIELDS if f != "justificativa"]
    datas = [("data", m.group(0)) for t in (card.get("justificativa"), *fatos)
             for m in _DATA.finditer(t or "")]
    return [v for t in tela for v in prose_lint.lint_tela(t)] + prose_lint.lint_fields(*outros) + datas


def _corrective_block(viols: list[tuple[str, str]]) -> str:
    """Retry hint ecoando os trechos vazados (recency anchor, last in prompt)."""
    trechos = sorted({v for _, v in viols})[:20]
    return (
        "<correcao_obrigatoria>\n"
        "Sua resposta anterior tem erros nestes trechos: "
        + "; ".join(repr(t) for t in trechos) + ".\n"
        "REESCREVA todos os campos de prosa. Nenhum termo da Lista B do\n"
        "<filtro_redacao_advogado>. A justificativa conta só os fatos, e nenhum campo usa a\n"
        "palavra risco. A justificativa e os fatos da linha do tempo não têm data. Todos os\n"
        "campos têm todos os acentos do português.\n"
        "</correcao_obrigatoria>"
    )


def _serve(card: Optional[dict]) -> bool:
    """O texto vai a tela se o unico defeito dele e um acento ou uma data: sem ele, a tela perde
    tambem a linha do tempo, que traz a data certa de cada fato."""
    return {c for c, _ in _lint_card(card)} <= {"sem_acento", "data"}


def _sem_fato_recusado(card: Optional[dict]) -> Optional[dict]:
    """Tira da linha do tempo o fato que a tela recusa. 1 fato recusado nao apaga o card: o card
    vazio marca a falha, e o motor paga o L3 de novo."""
    if card:
        card["linha_do_tempo"] = [f for f in card.get("linha_do_tempo") or []
                                  if _serve({"justificativa": f.get("fato")})]
    return card


# ── Main entry ─────────────────────────────────────────────────────────────


async def _call_llm(provider, prompt: str, model: str) -> tuple[Optional[dict], str, dict]:
    """1 LLM call -> (parsed_card_dict | None, raw_text, usage)."""
    response: LLMResponse = await provider.agenerate(
        prompt=prompt,
        model=model,
        temperature=0.0,
        response_schema=RedacaoCard,
        thinking_budget=0,
        max_tokens=8192,  # so prosa, nunca infla como o L3 gigante
    )
    raw = response.text
    usage = {
        "input_tokens": response.input_tokens or 0,
        "output_tokens": response.output_tokens or 0,
        "cached_tokens": getattr(response, "cached_tokens", 0) or 0,
        "cost_usd": (response.metadata.get("cost_usd", 0.0) if response.metadata else 0.0),
    }
    try:
        parsed = parse_llm_json(raw)
        card = RedacaoCard(**parsed).model_dump()
    except (json.JSONDecodeError, Exception) as e:  # noqa: BLE001
        logger.warning("REDACAO_PARSE_FAIL: %r | head=%r", e, raw[:200])
        card = None
    return card, raw, usage


async def redact_merito_synthesis(
    request: RedacaoRequest | dict,
    model: Optional[str] = None,
    provider: str = DEFAULT_PROVIDER,
) -> dict:
    """Escreve a prosa do merito, so com os fatos.

    Guard: prose_lint -> 1 retry ecoando vazamentos -> card vazio.
    Returns {card, raw_response, llm_raw_prompt, prompt_version, usage,
             prose_source, prose_leak_cats}.
    """
    if isinstance(request, dict):
        request = RedacaoRequest(**request)
    model = model or request.model or DEFAULT_MODEL
    if not request.movimentos:
        # sem catalogo nao ha linha do tempo, e a justificativa de 1 frase fica sem link
        logger.warning("REDACAO_SEM_CATALOGO merito_id=%s", request.merito_id)
    llm_provider = create_provider(provider)
    prompt = build_redacao_prompt(request)

    in_tok = out_tok = cached_tok = 0
    cost = 0.0
    leak_cats: list[str] = []
    raw_response = ""

    # Attempt 1.
    card, raw_response, u = await _call_llm(llm_provider, prompt, model)
    in_tok += u["input_tokens"]
    out_tok += u["output_tokens"]
    cost += u["cost_usd"]
    cached_tok += u["cached_tokens"]

    prose_source = "llm"
    viols = _lint_card(card)
    if viols:
        leak_cats = sorted({c for c, _ in viols})
        logger.info(
            "L3_PROSE_LEAK merito_id=%s risco=%s cats=%s n=%d",
            request.merito_id, request.risco_final, ",".join(leak_cats), len(viols),
        )
        try:
            novo, raw2, u2 = await _call_llm(llm_provider, prompt + "\n\n" + _corrective_block(viols), model)
        except Exception as e:  # noqa: BLE001 — o 1o texto ainda pode servir
            if not _serve(_sem_fato_recusado(card)):
                raise  # falha de rede: a rota responde 500, e o cliente tenta de novo
            logger.warning("REDACAO_RETRY_FAIL merito_id=%s: %r", request.merito_id, e)
        else:
            in_tok += u2["input_tokens"]
            out_tok += u2["output_tokens"]
            cost += u2["cost_usd"]
            cached_tok += u2["cached_tokens"]
            if _serve(_sem_fato_recusado(novo)):
                card, raw_response, prose_source = novo, raw2, "llm_retry"
    if not _serve(_sem_fato_recusado(card)):
        logger.warning(
            "L3_PROSE_SEM_TEXTO merito_id=%s risco=%s cause=%s",
            request.merito_id, request.risco_final, ",".join(leak_cats),
        )
        card, prose_source = {}, "sem_texto"

    usage = {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "cached_tokens": cached_tok,
        "cost_usd": cost,
        "model": model,
        "provider": provider,
        "model_variant": MODEL_VARIANT_TEXT,
    }
    return {
        "card": card,
        "raw_response": raw_response,
        "llm_raw_prompt": prompt,
        "prompt_version": REDACAO_PROMPT_VERSION,
        "usage": usage,
        "prose_source": prose_source,
        "prose_leak_cats": leak_cats,
    }


__all__ = ["redact_merito_synthesis", "build_redacao_prompt", "RedacaoRequest", "RedacaoCard"]
