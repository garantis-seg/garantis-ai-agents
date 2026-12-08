"""Helper Vision L1 — chamadas multimodais (PDF→Gemini Vision) do mov_factsheet (e do
ramo petição dele); `fetch_pdfs_from_gcs` também serve o confirmador C5 e o doc_indexer.

Acionado quando o caller fornece pelo menos 1 gcs_url no input. Todo payload sobe
INLINE (`types.Blob`), sob dois caps (14MiB total / 5MiB por PDF, com o 1o PDF da
fila isento do por-PDF) que deixam margem pro envelope — o limite do Gemini é ~20MB por request, e o SDK manda os
bytes em BASE64 (x4/3). Ver `_build_pdf_parts`.

⛔ Não há ramo Files API (`client.aio.files.upload`): com `vertexai=True` o SDK o recusa
(`ValueError`), e ele degradava o payload INTEIRO pra text-only sem rastro. O que não cabe
nos caps é DROPADO e CONTADO (`n_nao_enviados_cap` + log `VISION_INLINE_CAP_DROP`). A
exceção é o PDF acima do cap TOTAL quando o caller junta os cards (`lotes_out`): ele sobe
em lotes de páginas, 1 chamada por lote (`_vision_em_lotes`). `Part.from_uri(gs://)` segue
bloqueado por IAM/região não resolvidos.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Literal, Optional

from garantis_shared.llm_models import pensamento_zero_com_pdf

logger = logging.getLogger(__name__)

ModelVariant = Literal["text", "vision"]
MODEL_VARIANT_TEXT: ModelVariant = "text"
MODEL_VARIANT_VISION: ModelVariant = "vision"

# Limite concurrent GCS reads — evita exhaustion de connection pool em cascades
# com 100+ docs (1 fetch por doc).
_GCS_FETCH_SEMAPHORE_LIMIT = 5

# Cap de PDFs por chamada Gemini Vision — evita estouro de context window.
_MAX_PDFS_PER_CALL = 20

# Caps do payload inline. ⚠️ Sem ramo Files API (ver o docstring do módulo), eles são o
# ÚNICO teto: o que passa deles não é lido, é contado.
# ⭐ O TOTAL e 14MiB, e nao 15: o SDK manda os bytes em BASE64, entao 14MiB viram
# ~18,7MiB no fio — abaixo dos ~20MB do Gemini com folga pro prompt. 15MiB dava 20MiB
# exatos.
# ⭐ O POR PDF vale so do 2o em diante: a PECA — que o materializer poe na frente — passa
# de 5MB quando escaneada, e com o cap ela ficava CEGA. Nos anexos ele fica: sem ele, 1
# anexo grande tomaria o orcamento dos pequenos, e um 400 vindo dele (PDF sem pagina)
# cegaria tambem a peca.
_INLINE_TOTAL_BYTES_CAP = 14 * 1024 * 1024   # 14MiB
_INLINE_PER_PDF_BYTES_CAP = 5 * 1024 * 1024  # 5MiB, do 2o PDF em diante

# Sanity guard absoluto. PDF >100MB sinaliza bug upstream (GCS read errado).
# Dropa esse PDF específico mas NÃO bloqueia a Vision call dos restantes.
_MAX_PDF_BYTES = 100 * 1024 * 1024

_storage_client: Any = None


def _get_storage_client() -> Optional[Any]:
    """Singleton `google.cloud.storage.Client()`. None se lib não instalada."""
    global _storage_client
    if _storage_client is not None:
        return _storage_client
    try:
        from google.cloud import storage  # type: ignore
    except ImportError:
        logger.warning("[VisionL1] google-cloud-storage não instalado — pulando Vision path")
        return None
    _storage_client = storage.Client()
    return _storage_client


def _parse_gcs_url(gcs_url: str) -> tuple[str, str]:
    """gs://bucket/path -> (bucket, path). Raises ValueError pra URLs inválidos."""
    if not gcs_url.startswith("gs://"):
        raise ValueError(f"not a gs:// URL: {gcs_url}")
    body = gcs_url[5:]
    bucket, _, path = body.partition("/")
    if not bucket or not path:
        raise ValueError(f"malformed gs:// URL: {gcs_url}")
    return bucket, path


async def _fetch_pdf_bytes(storage_client, gcs_url: str) -> Optional[bytes]:
    """Baixa 1 PDF do GCS. None em qualquer erro (swallow + log)."""
    try:
        bucket_name, blob_path = _parse_gcs_url(gcs_url)
        blob = storage_client.bucket(bucket_name).blob(blob_path)
        return await asyncio.to_thread(blob.download_as_bytes)
    except Exception as exc:
        logger.warning(f"[VisionL1] GCS fetch failed for {gcs_url}: {exc}")
        return None


# Stub "acesso restrito" da jusbrasil — byte-idêntico, LibreOffice 1-pág "Documento não
# existe ou possui acesso restrito" (em proc trabalhista chega a ser metade dos PDFs
# baixados). Vision só devolveria "ilegível", então dropamos ANTES da call → cai no
# fallback text-only (mais barato) em vez de gastar tokens de PDF.
# (PDF 0-página/corrompido NÃO entra aqui: quem o resolve é o `ocr_gate._reserializa` —
# recompõe o PDF antes da call, então o 400 do Gemini é último recurso e não a defesa.
# Mantém este filtro stdlib-only e trivial de testar.)
# ponytail: hash-set de stubs conhecidos; cresce se a jusbrasil trocar o placeholder
# (sniff pelo texto "acesso restrito" seria o upgrade se virar zoo de variantes).
_KNOWN_UNREADABLE_PDF_SHA256 = {
    "cd7214ba72437d624548b9493174f7d51080670cc4eee2269db8f1a06b75f712",
}


def _pdf_is_unreadable(pdf_bytes: bytes) -> bool:
    """True se o PDF é um stub conhecido de 'acesso restrito' (byte-idêntico)."""
    import hashlib

    return hashlib.sha256(pdf_bytes).hexdigest() in _KNOWN_UNREADABLE_PDF_SHA256


async def fetch_pdfs_from_gcs(gcs_urls: list[str]) -> list[bytes]:
    """Baixa N PDFs do GCS em paralelo. Aplica sanity cap por PDF (100MB —
    defende contra bug de GCS read absurdo) e dropa PDFs ilegíveis/stub
    (`_pdf_is_unreadable`). Resto vai pra `call_vision_l1`, que dropa e conta o
    que não cabe nos caps inline (não há mais ramo Files API — ver o docstring
    do módulo).
    """
    if not gcs_urls:
        return []

    storage_client = _get_storage_client()
    if storage_client is None:
        return []

    semaphore = asyncio.Semaphore(_GCS_FETCH_SEMAPHORE_LIMIT)

    async def _bounded(url: str) -> Optional[bytes]:
        async with semaphore:
            return await _fetch_pdf_bytes(storage_client, url)

    capped = gcs_urls[:_MAX_PDFS_PER_CALL]
    if len(gcs_urls) > _MAX_PDFS_PER_CALL:
        logger.info(
            f"[VisionL1] {len(gcs_urls)} PDFs solicitados, cap={_MAX_PDFS_PER_CALL} "
            "aplicado pra evitar context overflow"
        )
    results = await asyncio.gather(*[_bounded(u) for u in capped])

    accepted: list[bytes] = []
    for b in results:
        if not b:
            continue
        if len(b) > _MAX_PDF_BYTES:
            logger.warning(
                f"[VisionL1] PDF {len(b)}B > {_MAX_PDF_BYTES}B sanity cap — dropado"
            )
            continue
        if _pdf_is_unreadable(b):
            logger.info(
                f"[VisionL1] PDF ilegível/stub ({len(b)}B) — dropado (skip Vision)"
            )
            continue
        accepted.append(b)

    return accepted


def _cabem_idx(pdf_bytes_list: list[bytes]) -> list[int]:
    """As POSIÇÕES dos PDFs que sobem inline, greedy na ordem recebida (o porquê:
    `_build_pdf_parts`)."""
    idx: list[int] = []
    total_bytes = 0
    for i, b in enumerate(pdf_bytes_list):
        if ((i > 0 and len(b) > _INLINE_PER_PDF_BYTES_CAP)
                or total_bytes + len(b) > _INLINE_TOTAL_BYTES_CAP):
            continue
        idx.append(i)
        total_bytes += len(b)
    return idx


def _build_pdf_parts(
    types, pdf_bytes_list: list[bytes], gate_out: Optional[dict] = None,
) -> list[Any]:
    """Constrói os parts inline. O que não cabe no cap é DROPADO e CONTADO;
    levanta ValueError só quando NADA cabe (aí não há chamada Vision a fazer).

    A seleção é greedy NA ORDEM RECEBIDA de propósito: no ramo de petição o
    materializer põe a PETIÇÃO NA FRENTE, então ordem == prioridade e quem paga
    o corte é o anexo periférico, não a peça.
    """
    idx_cabem = _cabem_idx(pdf_bytes_list)
    cabem = [pdf_bytes_list[i] for i in idx_cabem]
    total_bytes = sum(len(b) for b in cabem)

    n_dropados = len(pdf_bytes_list) - len(cabem)
    if gate_out is not None:
        gate_out["n_nao_enviados_cap"] = n_dropados
        # QUAIS, além de quantos: a posição na lista recebida. Quem sabe de que documento é
        # cada PDF é o caller (o `finally` de `call_l1_with_vision_fallback`).
        gate_out["idx_nao_enviados_cap"] = [
            i for i in range(len(pdf_bytes_list)) if i not in idx_cabem]
    if n_dropados:
        # WARNING, não info: é conteúdo aprovado pelo gate (logo, inalcançável no
        # texto) que o modelo NÃO vai ver. Sem esta linha o corte é indistinguível
        # de "não havia nada pra ler".
        logger.warning(
            "VISION_INLINE_CAP_DROP n_dropados=%d de=%d maior=%dB enviados_bytes=%d "
            "cap_por_pdf=%dB cap_total=%dB",
            n_dropados, len(pdf_bytes_list), max(len(b) for b in pdf_bytes_list),
            total_bytes, _INLINE_PER_PDF_BYTES_CAP, _INLINE_TOTAL_BYTES_CAP,
        )
    if not cabem:
        raise ValueError(
            f"VISION_INLINE_CAP_DROP: os {len(pdf_bytes_list)} PDFs excedem o cap "
            f"inline (maior={max(len(b) for b in pdf_bytes_list)}B, "
            f"cap_total={_INLINE_TOTAL_BYTES_CAP}B)"
        )

    return [
        types.Part(inline_data=types.Blob(mime_type="application/pdf", data=b))
        for b in cabem
    ]


async def call_vision_l1(
    provider,
    *,
    model: str,
    prompt: str,
    pdf_bytes_list: list[bytes],
    response_schema=None,
    temperature: float | None = 0.0,
    thinking_budget: int = 0,
    max_tokens: int | None = None,
    gate_out: Optional[dict] = None,
    seed: int | None = None,
) -> Any:
    """Chama Gemini Vision com PDFs + prompt text. Retorna LLMResponse.

    O payload é montado por `_build_pdf_parts`, que dropa e conta o que passa
    dos caps inline. `gate_out` (dict mutável, opcional) recebe
    `n_nao_enviados_cap` — inclusive quando NADA cabe e esta função levanta,
    que é o caso em que o caller mais precisa do número. Caller é responsável
    por garantir `pdf_bytes_list` não-vazio.

    `seed` (opcional) fixa o seed do sampler. ⚠️ Esta função monta o
    `GenerateContentConfig` À MÃO — ela NÃO passa por
    `GeminiProvider._build_config_params`, então o seed (como a temperature e o
    thinking_config acima) precisa ser fiado aqui explicitamente. `None` = no-op
    (Gemini sorteia), que é o contrato do `_utils/llm_seed.py::seed_for` com a
    flag OFF.

    `temperature` `None` = padrão do modelo: o config não leva temperature nem
    seed (a mesma regra do `GeminiProvider._build_config_params`).
    """
    if not pdf_bytes_list:
        raise ValueError("call_vision_l1 requires at least 1 PDF")

    client = provider._client
    types = provider._types

    pdf_parts = _build_pdf_parts(types, pdf_bytes_list, gate_out)
    parts = pdf_parts + [types.Part.from_text(text=prompt)]

    config_kwargs: dict[str, Any] = {}
    if temperature is not None:
        config_kwargs["temperature"] = temperature
    if response_schema is not None:
        config_kwargs["response_mime_type"] = "application/json"
        config_kwargs["response_schema"] = response_schema
    if max_tokens:
        config_kwargs["max_output_tokens"] = max_tokens
    # O parâmetro que desliga o raciocínio com PDF muda por modelo: o errado dá 400 a TODA
    # chamada, e o fallback pro texto esconde a recusa. Quem sabe qual serve é o registro.
    zero = pensamento_zero_com_pdf(model) if thinking_budget == 0 else None
    if zero:
        config_kwargs["thinking_config"] = types.ThinkingConfig(**zero)
    if seed is not None and temperature is not None:
        config_kwargs["seed"] = seed
    # Labels de cobranca (so Vertex): este caminho monta o config A MAO, entao o que
    # o `_build_config_params` poe sozinho tem de ser fiado aqui (como o seed acima).
    from ...providers.gemini import vertex_labels

    labels = vertex_labels(client)
    if labels:
        config_kwargs["labels"] = labels

    config = types.GenerateContentConfig(**config_kwargs)

    logger.info(
        f"[VisionL1] Calling Gemini Vision inline: {len(pdf_parts)} de "
        f"{len(pdf_bytes_list)} PDFs, sum_solicitado="
        f"{sum(len(b) for b in pdf_bytes_list)} bytes, model={model}, "
        f"thinking={zero or 'padrao'}"
    )

    response = await client.aio.models.generate_content(
        model=model,
        contents=parts,
        config=config,
    )

    from ...providers.base import LLMResponse
    from ...providers.gemini import _usage_tokens

    # Contagem e custo pelos MESMOS donos do caminho texto (GeminiProvider.agenerate):
    # `_usage_tokens` (cached + thinking no output) e `calculate_cost` do base.py,
    # que cobra o cacheado no `cached_per_1m`. ⛔ Formula local aqui diverge do ledger:
    # cobra o cacheado como input cheio e ignora os thoughts.
    input_tokens, output_tokens, cached_tokens = _usage_tokens(
        getattr(response, "usage_metadata", None)
    )
    cost = provider.calculate_cost(model, input_tokens, output_tokens, cached_tokens)

    return LLMResponse(
        text=response.text or "",
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        cached_tokens=cached_tokens,
        metadata={
            "cost_usd": round(cost, 6),
            "model_variant": MODEL_VARIANT_VISION,
            # o que o Gemini RECEBEU, não o que o caller pediu (o cap pode dropar).
            "pdfs_processed": len(pdf_parts),
        },
    )


async def _vision_em_lotes(
    provider, pdf_bytes_list: list[bytes], *, prompt: str, gate_out: Optional[dict],
    lotes_out: list, log_label: str, **kw: Any,
) -> Any:
    """O PDF acima do cap TOTAL, lido em lotes de páginas: 1 chamada Vision por lote.

    O que cabe sobe na chamada de sempre, com a MESMA seleção (`_cabem_idx`). Cada PDF acima
    do cap vira lotes que cabem nele (`ocr_gate.lotes_de_paginas`), cada lote numa chamada
    própria, com a parte dita no prompt. As chamadas rodam juntas, porque o engine dá ao
    L1 de doc-imagem o relógio de UMA chamada. Toda resposta lida vai para `lotes_out`, e
    o caller junta os cards. Devolve a 1ª resposta lida. Sem nenhuma, levanta a 1ª falha,
    e o caller cai no texto, como na falha da chamada única.

    Veredito: `n_lotes` (as chamadas) e `n_lotes_falha` (as que levantaram). `n_enviados`
    conta o PDF só quando TODA chamada dele leu: o PDF lido em parte fica fora, e a régua
    do CEGO o vê. `n_nao_enviados_cap` deixa de contar o PDF que subiu inteiro em lotes. O
    PDF com página que nem sozinha cabe segue nele: o lote dela não é chamado, e a tela do
    upload lê `n_nao_enviados_cap > 0` como "mande um arquivo menor", não "tente de novo".
    """
    from .ocr_gate import lotes_de_paginas

    idx_cabem = _cabem_idx(pdf_bytes_list)
    cabem = [pdf_bytes_list[i] for i in idx_cabem]
    # (dono, PDFs, prompt): dono None = a chamada do que cabe; i = o i-ésimo PDF acima do cap
    chamadas: list[tuple[Optional[int], list[bytes], str]] = (
        [(None, cabem, prompt)] if cabem else [])
    partidos: set[int] = set()  # PDF acima do cap com TODAS as páginas num lote que cabe
    idx_grandes = [k for k, b in enumerate(pdf_bytes_list) if len(b) > _INLINE_TOTAL_BYTES_CAP]
    grandes = [pdf_bytes_list[k] for k in idx_grandes]
    for i, grande in enumerate(grandes):
        try:
            partes = lotes_de_paginas(grande, _INLINE_TOTAL_BYTES_CAP)
        except Exception:
            partes = []  # o PDF que o pypdf não parte fica de fora, como sem lotes
        if partes and all(len(p) <= _INLINE_TOTAL_BYTES_CAP for p in partes):
            partidos.add(i)
        chamadas += [(i, [p], f"[PARTE {j}/{len(partes)} do PDF anexo, dividido por páginas"
                      f" — leia como continuação]\n\n{prompt}")
                     for j, p in enumerate(partes, 1) if len(p) <= _INLINE_TOTAL_BYTES_CAP]

    def _posicao(chamada) -> int:
        dono, pdfs, _p = chamada
        alvo = pdfs if dono is None else [grandes[dono]]
        return max(k for k, b in enumerate(pdf_bytes_list) if any(b is x for x in alvo))

    # O redutor junta os cards na ordem das chamadas, e o valor declarado por último vence
    # (a emenda vem depois da inicial): a ordem é a do último PDF de cada chamada na lista
    # do caller. O sort é estável, e as partes de um PDF seguem em ordem.
    chamadas.sort(key=_posicao)
    if not chamadas:
        # nada cabe e nada se parte: a chamada única levanta o erro do cap, como sempre
        return await call_vision_l1(provider, prompt=prompt, pdf_bytes_list=pdf_bytes_list,
                                    gate_out=gate_out, **kw)

    t0 = time.monotonic()
    res = await asyncio.gather(
        *[call_vision_l1(provider, prompt=p, pdf_bytes_list=b, **kw) for _d, b, p in chamadas],
        return_exceptions=True)
    dur_ms = int((time.monotonic() - t0) * 1000)
    falhos = {d for (d, _b, _p), r in zip(chamadas, res) if isinstance(r, BaseException)}
    lidas = [(d, r) for (d, _b, _p), r in zip(chamadas, res) if not isinstance(r, BaseException)]
    lotes_out.extend(r for _d, r in lidas)
    if gate_out is not None:
        # Fora do corte: o que coube e o PDF grande que se partiu inteiro em lotes.
        subiram = set(idx_cabem) | {idx_grandes[i] for i in partidos}
        gate_out.update({
            "n_lotes": len(chamadas),
            "n_lotes_falha": len(chamadas) - len(lidas),
            "n_enviados": (sum(r.metadata["pdfs_processed"] for d, r in lidas if d is None)
                           + len(partidos - falhos)),
            "n_nao_enviados_cap": len(pdf_bytes_list) - len(cabem) - len(partidos),
            "idx_nao_enviados_cap": [k for k in range(len(pdf_bytes_list)) if k not in subiram],
        })
    (logger.warning if falhos else logger.info)(
        "VISION_LOTES %s n_lotes=%d n_falha=%d n_nao_enviados_cap=%d dur_ms=%d bytes=%s erros=%s",
        log_label or "-", len(chamadas), len(chamadas) - len(lidas),
        len(pdf_bytes_list) - len(cabem) - len(partidos), dur_ms,
        [sum(len(b) for b in pdfs) for _d, pdfs, _p in chamadas],
        [repr(r)[:200] for r in res if isinstance(r, BaseException)],
    )
    if not lidas:
        raise next(r for r in res if isinstance(r, BaseException))
    return lidas[0][1]


async def call_l1_with_vision_fallback(
    provider,
    *,
    model: str,
    prompt: str,
    gcs_urls: list[str],
    response_schema,
    log_label: str = "",
    thinking_budget: int = 0,
    docs_text: Optional[list[tuple[Optional[str], Optional[str]]]] = None,
    max_tokens: int | None = None,
    gate_out: Optional[dict] = None,
    prompt_vision: Optional[str] = None,
    seed: int | None = None,
    lotes_out: Optional[list] = None,
) -> Any:
    """High-level helper do L1 (mov_factsheet, inclusive o ramo petição).

    Roteia entre Vision e Text:
    - ≥1 gcs_url + ≥1 PDF fetchável → Vision path
    - else → `provider.agenerate(prompt, model, ...)` text-only fallback

    Caller monta o prompt — esse helper só roteia + fetcha PDFs. Single
    source da Vision branch (elimina copy-paste em cada agent L1).

    GATE DE OCR (L1 v7): se `docs_text` (lista de (text_content, gcs_url[, so_capa]))
    for passado, aplica o gate por documento (ocr_gate.precisa_vision) — só os docs com
    texto-lixo OU página-imagem vão pro Vision; os demais ficam no texto do prompt.
    Sem `docs_text`, todo gcs_url baixado vai pro Vision, sem gate — o caller de produção
    sempre manda `docs_text` junto com `gcs_urls`; a forma sem gate é a que os testes do
    ramo Vision usam. Fallback seguro em qualquer falha do gate.

    O 3º elemento `so_capa` (opcional, default False) diz que o caller JÁ identificou
    a peça e que o texto extraído é a CAPA dela — o doc fura o piso de teor e o ramo
    "PDF tem texto nativo". Ver `ocr_gate.precisa_vision`. Nunca fura os fallbacks
    NEGATIVOS (sem PDF, PDF ilegível): lá o certo continua sendo ficar no texto.

    `log_label` é appended em warnings de fallback (ex: "mov_id=X").

    `gate_out` (dict mutável, opcional) recebe o VEREDITO do gate pro caller
    persistir: {n_docs, n_inalcancaveis, n_enviados, n_nao_enviados_cap,
    nao_enviados_cap_gcs, motivo}.
    É a metade write-time da sentinela — sem ela, "o gate não mandou nada" e "o
    gate nem rodou" produzem exatamente o mesmo silêncio no banco. `n_enviados`
    conta o que o Gemini REALMENTE recebeu: se a Vision call falhar e cair no
    texto, ele volta a 0 (o card é cego, e é isso que a métrica tem que dizer).
    `n_nao_enviados_cap` = quantos o cap dropou, e `nao_enviados_cap_gcs` = QUAIS (o
    `gcs_url` de cada um). Com 2 ou mais peças, só a URL diz se o PDF cortado é o que o
    operador mandou. Ela só existe no ramo com `docs_text` e só quando o cap cortou algum:
    ausente = nada cortado, ou não medido. Quando a chamada Vision falha (o
    Gemini recusa o payload, timeout, 400), o ramo de exceção acrescenta
    `n_falha_vision` (quantos o gate aprovou e o card não leu) + `erro_vision`
    (tipo + mensagem): é o que separa "nada coube" (`n_nao_enviados_cap>0`) de "o
    que coube tomou 400". Sem eles, `n_enviados=0` era indistinguível de "o gate
    não aprovou nada" e o card ia gravado como saudável.

    `prompt_vision` (opcional) é o prompt alternativo pro ramo VISION — o caller o
    monta sabendo que PODE haver anexo, e este helper decide se ele vale. Existe
    porque o gate só sabe se há PDF DEPOIS de baixar e julgar, e o prompt é montado
    ANTES: sem isto, ou o steering dos anexos entraria em toda chamada (mentindo no
    caminho texto, o grosso do volume) ou o helper teria que remontar prompt, o que é
    conhecimento do agent. Ausente ⇒ `prompt` nos dois ramos, como sempre.
    ⚠️ O fallback text-only usa SEMPRE `prompt`: se a Vision call falhar, não há
    anexo nenhum na chamada e o steering viraria instrução sobre PDF inexistente.

    `seed` (opcional) vai pros DOIS ramos — o caller escolhe UM seed por leitura, e
    qual ramo roda depende do gate, que ele não controla. Fiar só um ramo deixaria o
    determinismo dependendo de uma decisão de rota. `None` = no-op (Gemini sorteia).

    `lotes_out` (lista mutável, opcional) liga a leitura em LOTES do PDF aprovado acima do
    cap total (`_vision_em_lotes`): o helper faz 1 chamada por lote, põe as respostas
    nela e devolve a 1ª. Com 2 ou mais, quem junta os cards é o caller, que sabe o schema.
    Ausente ⇒ o PDF acima do cap fica de fora, como sempre. Sem PDF acima do cap, a lista
    fica vazia e a chamada é a de sempre, byte a byte.
    """
    if gate_out is not None:
        gate_out.update({"n_docs": 0, "n_inalcancaveis": 0, "n_enviados": 0,
                         "n_nao_enviados_cap": 0, "motivo": None})
    pdf_bytes_list: list[bytes] = []
    pdf_urls: Optional[list[str]] = None
    motivos: list[str] = []
    # Tempo síncrono do gate DENTRO do event loop: nele nenhum outro request da instância anda.
    gate_s = 0.0
    if gcs_urls:
        if docs_text:
            # GATE por documento: baixa e filtra só os que o gate aprova.
            from .ocr_gate import precisa_vision, texto_decide_sozinho
            # Alinhada a `pdf_bytes_list`: só este ramo sabe de que URL é cada PDF.
            pdf_urls = []
            for _par in docs_text:
                # 2 ou 3 elementos: o 3º (`so_capa`) é ADITIVO — caller antigo e o
                # fallback por `documentos_anexados` mandam pares, como sempre.
                text_content, gcs_url = _par[0], _par[1]
                so_capa = len(_par) > 2 and bool(_par[2])
                if not gcs_url:
                    continue
                if gate_out is not None:
                    gate_out["n_docs"] += 1
                if len(pdf_bytes_list) >= _MAX_PDFS_PER_CALL:
                    # O cap de `fetch_pdfs_from_gcs` NÃO alcança este ramo: aqui o
                    # fetch é 1 URL por vez, então a lista cresceria sem teto (o
                    # conjunto multi-doc da petição passa de 20). Corta aqui.
                    # WARNING, não info: no ramo de petição os documentos chegam
                    # com a PETIÇÃO NA FRENTE (o materializer ordena assim de
                    # propósito), então bater este cap significa que sobrou parte de
                    # peça sem ser lida — e corte silencioso do documento mais
                    # importante do produto é o pior modo de falha aqui.
                    logger.warning(
                        f"[VisionL1] {log_label}: cap={_MAX_PDFS_PER_CALL} PDFs atingido"
                        f" no gate per-doc ({len(docs_text)} docs no conjunto); os"
                        " restantes ficam no texto",
                    )
                    break
                # route-by-has_text: doc com texto USÁVEL fica no texto do prompt SEM
                # baixar o PDF — o ingest já extraiu o text-layer (born-digital). Só
                # doc-imagem/texto-lixo (vazio ou garbage) baixa + passa pelo gate. Assim o
                # custo do Vision ON é ∝ nº de docs-imagem, não ao total de docs.
                # ⚠️ `not texto_lixo(...)` sozinho deixaria o Sinal 1 (área de imagem)
                # INALCANÇÁVEL justamente pro caso que ele foi escrito pra pegar: scan cujo
                # único texto é o carimbo do PJe / rodapé do ESAJ — limpo pro rmgarbage, e
                # com a peça presa na imagem. `texto_decide_sozinho` soma o piso de TEOR.
                # ⛔ `so_capa` FURA este corte, e sem isso a regra da peça-identificada
                # é NO-OP: o cohort dela tem teor de capa (entre o piso de 400 e 2.000
                # chars), passa folgado no piso e o PDF nem seria baixado.
                # O piso pergunta "dá pra confiar no texto?"; quando o caller já sabe
                # que o texto é a CAPA de uma peça que ele identificou pelo TÍTULO, a
                # resposta veio de fora e não é o tamanho que a dá.
                if not so_capa and texto_decide_sozinho(text_content):
                    continue
                try:
                    raw = await fetch_pdfs_from_gcs([gcs_url])
                    pdf_bytes = raw[0] if raw else None
                except Exception:
                    pdf_bytes = None
                t0 = time.perf_counter()
                manda, info = precisa_vision(text_content, pdf_bytes, so_capa=so_capa)
                gate_s += time.perf_counter() - t0
                if manda:
                    pdf_bytes_list.append(info.get("_pdf_bytes") or pdf_bytes)
                    pdf_urls.append(gcs_url)
                    if gate_out is not None:
                        gate_out["n_inalcancaveis"] += 1
                    # ⛔ `motivos` (plural) e o dict de PAGINA (`imagem`/`vetor`/`vazia`), e
                    # so ele era agregado: doc que vai pro Vision por TEXTO-LIXO ou por
                    # `so_capa` tem paginas OK, entao entrava com dict VAZIO e a causa
                    # sumia — as duas que a pergunta "por que tanto Vision?" precisa contar.
                    # O `motivo` (singular) discrimina as tres; o prefixo antes do " ("
                    # tira a contagem variavel (`3/40 inalcancavel (...)`), que faria cada
                    # doc virar uma chave propria e o agregado nao agregar nada.
                    nota = info.get("_nota") or {}
                    por_pagina = nota.get("motivos") or {}
                    motivos.extend(por_pagina)
                    if not por_pagina:
                        motivos.append((nota.get("motivo") or "?").split(" (")[0])
        else:
            pdf_bytes_list = await fetch_pdfs_from_gcs(gcs_urls)

    if gate_out is not None and motivos:
        gate_out["motivo"] = ",".join(sorted(set(motivos)))

    if pdf_bytes_list or gate_s:
        # ⭐ O POR QUE, no unico lugar que TODO caller alcanca. O `gate_out` volta "pro
        # caller PERSISTIR": os materializers do L1 (mov e peticao, no garantis-shared)
        # gravam o veredito no `raw_ref` do card. O `gate_s` mora so aqui, no log.
        # ⚠️ Busca por `jsonPayload`, nunca `textPayload:` (devolve zero neste projeto).
        # A linha sai tambem quando o gate recusa tudo: o loop ficou parado do mesmo jeito.
        logger.info(
            "[VisionL1] GATE %s: enviando %d de %d docs · motivo=%s · gate_s=%.1f",
            log_label or "-", len(pdf_bytes_list),
            (gate_out or {}).get("n_docs", 0), (gate_out or {}).get("motivo") or "?",
            gate_s,
        )
    if pdf_bytes_list:
        try:
            if lotes_out is not None and any(
                    len(b) > _INLINE_TOTAL_BYTES_CAP for b in pdf_bytes_list):
                return await _vision_em_lotes(
                    provider, pdf_bytes_list, gate_out=gate_out, lotes_out=lotes_out,
                    log_label=log_label, model=model, prompt=prompt_vision or prompt,
                    response_schema=response_schema, temperature=0.0,
                    thinking_budget=thinking_budget, max_tokens=max_tokens, seed=seed,
                )
            resposta = await call_vision_l1(
                provider,
                model=model,
                prompt=prompt_vision or prompt,
                pdf_bytes_list=pdf_bytes_list,
                response_schema=response_schema,
                temperature=0.0,
                thinking_budget=thinking_budget,
                max_tokens=max_tokens,
                gate_out=gate_out,
                seed=seed,
            )
            if gate_out is not None:
                # o cap pode ter dropado parte: `n_enviados` é o que subiu, não o
                # que o gate aprovou — senão a sentinela lê leitura que não houve.
                # ⛔ LIDO da resposta, nunca recalculado por subtração aqui: quem
                # sabe quantos PDFs subiram é `_build_pdf_parts`, e ele já publica
                # isso em `pdfs_processed`. Subtrair só coincide enquanto o cap for
                # o ÚNICO motivo de drop — no dia do segundo motivo os dois números
                # divergiriam DENTRO da mesma resposta.
                gate_out["n_enviados"] = resposta.metadata["pdfs_processed"]
            return resposta
        except Exception as exc:
            # Guard: Gemini 400 (ex: "document has no pages" em PDF corrompido) ou
            # qualquer falha da Vision call NÃO pode derrubar a cascade — cai no
            # text-only abaixo. ponytail: fallback existente cobre; sem reraise.
            # ⛔ Degradar é o certo; degradar MUDO é o defeito: sem o carimbo no
            # `gate_out`, o card sairia com `n_enviados=0` e `errors=0`, indistinguível
            # de "o gate não aprovou nada".
            if gate_out is not None:
                gate_out["n_falha_vision"] = len(pdf_bytes_list)
                gate_out["erro_vision"] = f"{type(exc).__name__}: {exc}"[:300]
            logger.warning(
                "VISION_CALL_FAIL %s modelo=%s n_aprovados=%d n_nao_enviados_cap=%s erro=%r;"
                " fallback pra text-only",
                log_label, model, len(pdf_bytes_list),
                (gate_out or {}).get("n_nao_enviados_cap"), exc,
            )
        finally:
            # Troca as POSIÇÕES do corte pelo `gcs_url` de cada PDF cortado. ⛔ Só quando o
            # teto cortou algum: o gate vai pro `raw_ref`, que o `content_hash` cobre, e chave
            # nova em todo gate faria o L2 pagar de novo. Sem `pdf_urls` (o ramo sem gate por
            # documento) a lista desalinha, e a chave também fica de fora.
            if gate_out is not None:
                idx_cortados = gate_out.pop("idx_nao_enviados_cap", None)
                if pdf_urls is not None and idx_cortados:
                    gate_out["nao_enviados_cap_gcs"] = [pdf_urls[i] for i in idx_cortados]
    elif gcs_urls:
        logger.warning(
            f"[VisionL1] {log_label}: 0 PDFs fetchados; fallback pra text-only",
        )

    return await provider.agenerate(
        prompt=prompt,
        model=model,
        temperature=0.0,
        response_schema=response_schema,
        thinking_budget=thinking_budget,
        max_tokens=max_tokens,
        seed=seed,
    )
