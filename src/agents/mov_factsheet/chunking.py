# -*- coding: utf-8 -*-
"""Chunk map-reduce de PEÇA grande no L1.

Peça (petição/sentença/acórdão...) > ~200k chars estoura o L1 (Gemini >60s →
TIMEOUT_LAYER1_S). Decisão do Elton: peça = ler COMPLETO (não head+tail como
evidência). Solução: split em chunks de CHUNK_SIZE → classifica cada um em PARALELO
→ reduz por semântica de campo.

Aqui só split + reduce (puros, testáveis). A orquestração (gather das N calls)
fica no agent.py — `_classify_chunked` recursa em classify_mov_factsheet com
_no_chunk=True (cada chunk <CHUNK_SIZE → 1 call normal), reduz os cards JÁ
construídos e RE-DERIVA (categoria/status/...) pra consistência.
"""
from __future__ import annotations

# split_text/sum_usage genéricos + a orquestração map_reduce_classify moram no
# garantis_shared.llm_chunking (L2/L3 reusam). split/reduce POR-LAYER do L1
# (split_large_peca_variants/reduce_peca_cards) ficam aqui. Re-export (alias
# redundante = re-export intencional, ruff não dropa) pra
# callers/tests existentes seguirem importando daqui: _split_text é usado internamente,
# sum_usage é só re-export.
from garantis_shared.engine_v6.persistence.peticao_contract import (
    CHAVE_PAPEL_ADMIN,
    resolve_admin_papel,
)
from garantis_shared.llm_chunking import split_text as _split_text
from garantis_shared.llm_chunking import sum_usage as sum_usage

from .prompts_v4 import _doc_reading_profile
from .schemas import DocAnexado

CHUNK_SIZE = 180_000   # < 200k (margem pro marcador + mov + outros docs no prompt;
                       # 200k de prompt é o teto comprovado dos 60s)
_RESUMO_CAP = 3000
_REL = {"alta": 3, "media": 2, "baixa": 1, "ruido": 0}
_DC_RANK = {"debito": 3, "credito": 2, "incerto": 1}
#: A ordem do custo: o 'outro' tira o `objeto_fiscal` no frontend-api (o erro CARO), e sai só quando
#: nenhum pedaço disse 'fiscal' nem 'incerto'.
_OA_RANK = {"fiscal": 3, "incerto": 2, "outro": 1}


def split_large_peca_variants(docs: list[DocAnexado]) -> list[list[DocAnexado]] | None:
    """Se há UMA peça > CHUNK_SIZE, devolve N variantes de docs (a peça trocada por
    cada chunk, com marcador de parte). None se nenhum chunk é necessário.

    ponytail: trata a MAIOR peça grande. 2+ peças gigantes no mesmo mov (raro) — as
    outras seguem inteiras na variante (podem ser lentas); upgrade: chunkar todas.
    """
    big_idx, big_len = None, CHUNK_SIZE
    for i, d in enumerate(docs):
        if len(d.text_content or "") > big_len and _doc_reading_profile(d) == "peca":
            big_idx, big_len = i, len(d.text_content or "")
    if big_idx is None:
        return None
    big = docs[big_idx]
    pieces = _split_text(big.text_content or "", size=CHUNK_SIZE)  # len>CHUNK_SIZE ⇒ ≥2 pedaços
    n = len(pieces)
    variants: list[list[DocAnexado]] = []
    for j, piece in enumerate(pieces):
        marked = f"[PARTE {j + 1}/{n} de documento dividido — leia como continuação]\n{piece}"
        chunk_doc = big.model_copy(update={"text_content": marked})
        variants.append([chunk_doc if k == big_idx else d for k, d in enumerate(docs)])
    return variants


def _union(cards: list[dict], field: str, key: str) -> list[dict]:
    """Union dedup por `key` (cdas por numero, processos_citados por cnj)."""
    seen, out = set(), []
    for c in cards:
        for item in (c.get(field) or []):
            k = (item or {}).get(key)
            if k and k not in seen:
                seen.add(k)
                out.append(item)
    return out


def _union_admin(cards: list[dict]) -> list[dict]:
    """O `_union` dos PAs citados, com o PAPEL consolidado sobre TODOS os chunks.

    O `_union` guarda o item do 1º chunk que trouxe o número, e o papel iria junto: chunk 1
    `precedente` + chunk 2 `discutido` do MESMO número dava `precedente` — o PA sairia do
    conexo por depender de onde o corte caiu. O papel é o do CONJUNTO das menções, pela regra
    ÚNICA do contrato (`resolve_admin_papel`, o mais inclusivo vence), a mesma que o sink
    aplica dentro de uma leitura. O resto do item (tipo/uf/contexto/par) segue o do 1º chunk.
    ⚠️ Só sobrescreve quando há claim válida: sem nenhuma, o item fica como veio — e um papel
    fora do domínio continua chegando ao sink, que conta o drift."""
    papeis: dict = {}
    for c in cards:
        for item in (c.get("processos_administrativos_citados") or []):
            k = (item or {}).get("numero")
            if k:
                papeis.setdefault(k, []).append(item.get(CHAVE_PAPEL_ADMIN))
    out = []
    for item in _union(cards, "processos_administrativos_citados", "numero"):
        papel = resolve_admin_papel(papeis.get(item.get("numero"), ()))
        out.append({**item, CHAVE_PAPEL_ADMIN: papel} if papel is not None else item)
    return out


def _nomes_intimados(cards: list[dict]) -> str | None:
    """Os nomes intimados de TODOS os pedaços: o coexecutado num pedaço e o Tomador noutro. O
    pedaço que intima sem nomear deixa o card sem nome: a parte sem nome pode ser o Tomador, e
    o polo decide."""
    if any(c.get("intimacao_pagamento_polo") and not c.get("intimacao_pagamento_parte") for c in cards):
        return None
    return "; ".join(dict.fromkeys(
        c["intimacao_pagamento_parte"] for c in cards if c.get("intimacao_pagamento_parte"))) or None


def reduce_peca_cards(cards: list[dict]) -> dict:
    """Combina N cards (built MovFactSheetCardV4 dicts) de chunks de UM doc → 1 card base.

    Semântica por campo:
      relevancia = max; tipo_doc = do chunk mais relevante (evita 'outros');
      decisao, recorrente_parte e pedido_parte = chunk com sinal mais forte (transito > natureza >
      tem_decisao);
      evento_garantia = 1o chunk com evento != nenhum, e a 'apresentacao' só sem outro evento. O `subtipo` que
      falta nele = o do 1o que o traz;
      valores = max não-null/campo;
      resumo = concat não-ruido (dedup); cdas/citados = union;
      admin citados = union com o PAPEL consolidado sobre os chunks (`_union_admin`);
      valor_causa_declarado/evidencia = o PAR do último chunk que declarou;
      debito_ou_credito/evidencia = o PAR do chunk de resposta mais forte (debito > credito >
      incerto), não o último;
      objeto_da_acao/evidencia = o PAR do chunk de resposta mais forte (fiscal > incerto > outro);
      pagamento_declarado_polo/trecho = o PAR do 1o chunk que traz o polo;
      ataque_garantia_tipo/polo/trecho = o TRIO do 1o chunk que pede 'acionar'; sem ele, o do 1o 'recusar';
      causa_suspensao/efeito_divida = o PAR com o trecho, do chunk que decide (como recorrente/pedido_parte).
    Derivados (categoria/status/...) NÃO são reduzidos — re-derive no caller.
    """
    assert cards, "reduce sem cards"
    best_rel = max(cards, key=lambda c: _REL.get(c.get("relevancia_merito"), 0))

    def dec_score(c: dict):
        d = c.get("decisao") or {}
        return (bool(d.get("transito_certificado")), d.get("natureza") is not None, bool(d.get("tem_decisao")))

    best_dec = max(cards, key=dec_score)
    pago = next((c for c in cards if c.get("pagamento_declarado_polo")), {})
    ataque = next((c for t in ("acionar", "recusar") for c in cards if c.get("ataque_garantia_tipo") == t), {})

    eventos = [c.get("evento_garantia") or {"tipo": "nenhum"} for c in cards]
    # O juízo não apresenta garantia: na decisão, a 'apresentacao' é o que o relatório conta, e o ato vence.
    eg = min(eventos, key=lambda e: {"nenhum": 2, "apresentacao": 1}.get(e.get("tipo") or "nenhum", 0))
    if not eg.get("subtipo") and (subtipo := next((e["subtipo"] for e in eventos if e.get("subtipo")), None)):
        eg = {**eg, "subtipo": subtipo}

    def vmax(field: str):
        vals = [(c.get("valores") or {}).get(field) for c in cards]
        vals = [v for v in vals if v is not None]
        return max(vals) if vals else None

    tipo = best_rel.get("tipo_doc")
    if tipo in (None, "outros"):
        tipo = next((c.get("tipo_doc") for c in cards if c.get("tipo_doc") not in (None, "outros")), tipo)

    seen, resumos = set(), []
    for c in cards:
        if c.get("relevancia_merito") == "ruido":
            continue
        r = (c.get("resumo_ato") or "").strip()
        if r and r not in seen:
            seen.add(r)
            resumos.append(r)
    resumo = " ".join(resumos)[:_RESUMO_CAP] or (cards[0].get("resumo_ato") or "")

    out: dict = {
        "mov_id": cards[0].get("mov_id"),
        "resumo_ato": resumo,
        "tipo_doc": tipo,
        "relevancia_merito": best_rel.get("relevancia_merito", "baixa"),
        "decisao": best_dec.get("decisao") or {},
        "evento_garantia": eg,
        "valores": {
            "valor_debito_executado": vmax("valor_debito_executado"),
            "valor_garantia": vmax("valor_garantia"),
        },
        "data_inferida_ato": next((c.get("data_inferida_ato") for c in cards if c.get("data_inferida_ato")), None),
        # Fora do reduce, a peça chunkada perderia o campo do E10 em silêncio.
        "intimacao_pagamento_polo": next(
            (c.get("intimacao_pagamento_polo") for c in cards if c.get("intimacao_pagamento_polo")), None),
        "intimacao_pagamento_parte": _nomes_intimados(cards),
        # O `provido` e a `natureza` vêm do pedaço que decide, e os 2 nomes andam com eles: o nome de
        # outro pedaço pode ser o de outro recurso ou o de outro pedido, citado no relatório.
        "recorrente_parte": best_dec.get("recorrente_parte"),
        "pedido_parte": best_dec.get("pedido_parte"),
        # O polo e o trecho do pagamento declarado andam juntos: os 2 vêm do 1º pedaço que traz o polo.
        "pagamento_declarado_polo": pago.get("pagamento_declarado_polo"),
        "pagamento_declarado_trecho": pago.get("pagamento_declarado_trecho"),
        "ataque_garantia_tipo": ataque.get("ataque_garantia_tipo"),
        "ataque_garantia_polo": ataque.get("ataque_garantia_polo"),
        "ataque_garantia_trecho": ataque.get("ataque_garantia_trecho"),
        # O motivo e o efeito andam com o trecho e com a decisão: os 2 vêm do pedaço que decide. O par de outro pedaço
        # pode ser o de outra decisão, citada no relatório.
        **{k: best_dec.get(k) for k in ("causa_suspensao", "causa_suspensao_trecho",
                                        "efeito_divida", "efeito_divida_trecho")},
    }
    if cards[0].get("data"):
        out["data"] = cards[0]["data"]
    if any(("cdas" in c or "processos_citados" in c) for c in cards):  # ramo petição
        out["cdas"] = _union(cards, "cdas", "numero")
        out["processos_citados"] = _union(cards, "processos_citados", "cnj")
        # ⚠️ processos_administrativos_citados tem de entrar no reduce: fora dele, toda peça
        # chunkada perde os admin_item EM SILÊNCIO — card normal, custo normal, referência
        # faltando. Vai com o PAPEL consolidado sobre os chunks — ver `_union_admin`.
        out["processos_administrativos_citados"] = _union_admin(cards)
        # O MESMO furo vale pro valor da causa: sem estas linhas a peça chunkada o perde em
        # SILÊNCIO, e a declaração mora justamente no FIM da peça (último chunk). O par sai
        # de UM chunk só, o ÚLTIMO que declarou: o conjunto chega em ordem cronológica (a
        # emenda depois da inicial), e a evidência tem de ser do mesmo trecho que o valor.
        vc = next((c for c in reversed(cards) if c.get("valor_causa_declarado") is not None), {})
        out["valor_causa_declarado"] = vc.get("valor_causa_declarado")
        out["valor_causa_evidencia"] = vc.get("valor_causa_evidencia")
        # Débito ou crédito: o mesmo furo, mas a regra é por CONTEÚDO, não por posição — o
        # último pedaço pode ser só anexos ('incerto') ou o formulário do pedido de crédito.
        # 'debito' vence 'credito', que vence 'incerto' (a mesma regra do conexo: 1 débito
        # basta), e o par sai de UM pedaço, de preferência o que tem evidência.
        dc = max(cards, key=lambda c: (_DC_RANK.get(c.get("debito_ou_credito"), 0),
                                       bool((c.get("debito_ou_credito_evidencia") or "").strip())))
        out["debito_ou_credito"] = dc.get("debito_ou_credito")
        out["debito_ou_credito_evidencia"] = dc.get("debito_ou_credito_evidencia")
        # O objeto da ação: a mesma regra por conteúdo, na ordem do `_OA_RANK`.
        oa = max(cards, key=lambda c: (_OA_RANK.get(c.get("objeto_da_acao"), 0),
                                       bool((c.get("objeto_da_acao_evidencia") or "").strip())))
        out["objeto_da_acao"] = oa.get("objeto_da_acao")
        out["objeto_da_acao_evidencia"] = oa.get("objeto_da_acao_evidencia")
    return out
