"""Prompt pro merito_synthesis agent (engine v6_meritos camada 3).

Output PRIMARIO da engine - risco + justificativa por merito.

Estrutura modular: blocos COMUNS (intro, glossario, cards, etc.) + blocos
PLUGAVEIS dispatch por `tipo_judicial` dominante (fiscal/trabalhista/civel/
misto). Routing determ. via `_determine_tipo_dominante()` com threshold 80%
pra escolher variant; abaixo disso cai pra 'misto' (fallback generico com
confidence reduzido).

Padrao arquitetural: ver memory `engine-v6-prompt-modular-pattern`.
"""

from collections import Counter
from typing import Literal

from .schemas import (
    CDACardMin,
    MeritoSynthesisRequest,
    ProcessoSynthesisMin,
    RedacaoRequest,
    TomadorCardMin,
)


# Bump quando alterar build_merito_synthesis_prompt OU MeritoSynthesisCard
# schema. Sufixo `-{tipo}` via _prompt_version_for() rastreia variant em
# telemetria.engine_llm_calls. O que cada versao mudou esta no git; ficam aqui os
# invariantes que elas firmaram:
#   - Output enforced pelo response_schema nativo (MeritoSynthesisCard): o schema nao
#     tem dict[str, Any] e os enums sao Literal[...] strict (ver agent.py).
#   - Jurisprudencia NAO entra no L3: vive no L2, e contar de novo aqui e double-counting.
#   - A MATRIZ DE RISCO (estagio processual) e o UNICO decisor do nivel; a
#     probabilidade_exito (chance de vencer a causa) e CONTEXTO de apoio. Misturar as
#     duas matrizes Daycoval causa over-rating sistematico.
#   - O Tomador entra como FATO (razao_social/CNPJ via _build_glossary_roles) + 1 linha
#     anti-inversao, sem a regra dura tomador==vencedor (que contradiz a matriz).
#   - ⛔ O snapshot anterior NAO e renderizado: ancora o LLM no risco anterior e quebra o
#     seed deterministico (o seed_for inclui o prompt, e o snapshot muda a cada
#     cascade). O request nem tem o campo: payload antigo que o mande e ignorado.
#   - O evento decisivo e marcado INLINE na justificativa como link markdown
#     `[frase](CNJ)` (instrucao 12); o campo `citacoes` e DERIVADO em codigo pelo
#     materializer do garantis-shared, e o front (garantis-app citacao-tags.ts)
#     renderiza a tag no lugar.
#   - A prosa visivel ao advogado sai sem jargao interno: _build_filtro_redacao() e a
#     ultima coisa do prompt.
#   - Sem truncagem de dado no render (decisao do Elton); a excecao e o bound
#     head+tail do lifecycle_garantia (abaixo).
PROMPT_VERSION_BASE = "merito_synthesis.v2.12"


def _prompt_version_for(tipo: str) -> str:
    """Concatena base + tipo dominante p/ telemetria.

    Strings produzidas: `<PROMPT_VERSION_BASE>-fiscal`, `-trabalhista`, `-civel` e
    `-misto` (+ `__ab_<bucket>` quando ha bucket).

    Query pela familia: WHERE prompt_version LIKE 'merito_synthesis.v%'
    """
    return f"{PROMPT_VERSION_BASE}-{tipo}"


# ─── Card summarizers (input cards → string fragments) ─────────────────────


# Bound do lifecycle_garantia no prompt do L3: processo gigante gera centenas de eventos
# de lifecycle, e renderizá-los inteiros faz o L3 ecoar+amplificar em ciclo_garantia →
# JSON malformado → parse fail → indeterminado. head+tail preserva origem
# (apresentação/aceitação) + estado atual; o miolo repetido é omitido.
_LIFECYCLE_HEAD = 20
_LIFECYCLE_TAIL = 20
_LIFECYCLE_MAX = _LIFECYCLE_HEAD + _LIFECYCLE_TAIL  # acima disso → head+tail


def _summarize_processo_synthesis(ps: ProcessoSynthesisMin) -> str:
    """Bloco de 1 processo_synthesis pro prompt."""
    parts = [f"=== PROCESSO {ps.processo_numero}"]
    if ps.role_no_merito:
        parts[0] += f" ({ps.role_no_merito})"
    if ps.classe:
        parts.append(f"  Classe: {ps.classe}")
    if ps.tipo_judicial:
        parts.append(f"  Tipo: {ps.tipo_judicial}")
    pe = ps.probabilidade_exito or {}
    if pe.get("classificacao"):
        prob_str = f"  Prob. Exito (Daycoval): {pe['classificacao']} (score={pe.get('score')})"
        if pe.get("justificativa"):
            prob_str += f" — {pe['justificativa'] or ''}"
        parts.append(prob_str)
        if pe.get("criterios_aplicados"):
            for c in pe["criterios_aplicados"] or []:
                parts.append(f"    crit: {c}")
    if ps.estado_processual:
        parts.append(f"  Estado: {ps.estado_processual}")
    dv = ps.decisao_vigente or {}
    if dv.get("sentido") or dv.get("natureza"):
        parts.append(
            f"  Decisao vigente: {dv.get('natureza') or '?'} "
            f"({dv.get('sentido') or '?'}, instancia={dv.get('instancia') or '?'}, "
            f"data={dv.get('data') or '?'}, transito={dv.get('transito_certificado')}, "
            f"recorrida={dv.get('recorrida')})"
        )
    if ps.trajetoria_dentro_processo and ps.trajetoria_dentro_processo != "indefinida":
        parts.append(f"  Trajetoria interna: {ps.trajetoria_dentro_processo}")
    pivo = ps.peca_pivo_candidata or {}
    if pivo.get("mov_id"):
        parts.append(f"  Peca-pivo candidata: mov_id={pivo['mov_id']} ({pivo.get('motivo') or ''})")
    lc = ps.lifecycle_garantia or []
    if lc:
        shown = (
            lc if len(lc) <= _LIFECYCLE_MAX
            else lc[:_LIFECYCLE_HEAD] + [None] + lc[-_LIFECYCLE_TAIL:]
        )
        parts.append(f"  Lifecycle garantia ({len(lc)} eventos):")
        for ev in shown:
            if ev is None:
                omit = len(lc) - _LIFECYCLE_HEAD - _LIFECYCLE_TAIL
                parts.append(
                    f"    [... {omit} eventos intermediários omitidos "
                    "(origem e estado atual preservados) ...]"
                )
                continue
            parts.append(
                f"    {ev.get('data') or '?'} | {ev.get('evento')} "
                f"({ev.get('tipo_garantia') or 'na'}) -> {ev.get('status_pos')}"
            )
    val_parts = []
    if ps.valor_em_disputa:
        val_parts.append(f"em_disputa=R$ {ps.valor_em_disputa:,.0f}".replace(",", "."))
    if ps.valor_garantia:
        val_parts.append(f"garantia=R$ {ps.valor_garantia:,.0f}".replace(",", "."))
    if val_parts:
        parts.append(f"  Valores: {', '.join(val_parts)}")
    return "\n".join(parts)


def _summarize_cda(cda: CDACardMin) -> str:
    parts = [f"  CDA {cda.cda_number or '?'}"]
    if cda.tipo_tributo:
        parts.append(cda.tipo_tributo)
    if cda.ente:
        parts.append(cda.ente)
    if cda.valor:
        parts.append(f"R$ {cda.valor:,.0f}".replace(",", "."))
    if cda.aiim_number_associado:
        parts.append(f"AIIM:{cda.aiim_number_associado}")
    if cda.notes:
        parts.append(cda.notes)
    return " | ".join(parts)


def _summarize_tomador(tom: TomadorCardMin) -> str:
    """Renderiza summary tomador pro prompt L3.

    NAO entram 4 sinais selection-biased:
      - total_processos_vivos (so vemos processos monitorados Garantis)
      - total_apolices_ativas (so apolices Garantis, nao outras seguradoras)
      - taxa_apolice_recusada (so recusas que registramos)
      - taxa_descumprimento_acordo (so descumprimentos que vimos)
    Politica: nao usar esses sinais, porque nao temos visao 100% do mercado. O
    risco vem do estado processual + Matriz Daycoval (a jurisprudencia externa
    entra pelo L2).

    Signals mantidos (info externa legitima OR identity):
      - nome / cnpj_basico (identity)
      - rj_atual (publico via CVM/JUCESP)
      - alertas (vem de fontes externas Predictus/etc, NAO selection-biased)
    """
    parts = [f"  Tomador: {tom.nome or tom.cnpj_basico or '?'}"]
    h = tom.historico or {}
    if h.get("rj_atual"):
        parts.append("RJ atual = TRUE")
    if tom.alertas:
        parts.append("ALERTAS: " + ", ".join(tom.alertas))
    return " | ".join(parts)


# ─── Routing (axis: tipo_judicial dominante) ───────────────────────────────


def _determine_tipo_dominante(
    processo_syntheses: list[ProcessoSynthesisMin],
) -> Literal["fiscal", "trabalhista", "civel", "misto"]:
    """Determina tipo_judicial dominante do merito.

    Threshold 80%: o tipo mais comum precisa cobrir >=80% dos processos
    com tipo nao-NULL pra ser eleito 'dominante'. Abaixo disso retorna
    'misto' (fallback generico).

    Retorna 'misto' quando:
    - processo_syntheses vazio
    - todos tipos NULL (sinal nao disponivel pra dispatch determ.)
    - tipo mais comum cobre <80% dos processos

    Tie-breaking: Counter.most_common(1) usa ordem de insercao pra empate.
    Empates 50/50 entre 2 tipos -> sempre <80% -> 'misto'.
    """
    if not processo_syntheses:
        return "misto"
    tipos = [p.tipo_judicial for p in processo_syntheses if p.tipo_judicial]
    if not tipos:
        return "misto"
    counter = Counter(tipos)
    most_common, count = counter.most_common(1)[0]
    if count / len(tipos) >= 0.8:
        return most_common  # type: ignore[return-value]
    return "misto"


# ─── Common prompt blocks (no axis variation) ──────────────────────────────


def _build_intro() -> str:
    """Apresentacao do papel + tarefa. Comum a todos os tipos."""
    return (
        "Voce e analista juridico-securitario brasileiro especializado em SEGURO GARANTIA JUDICIAL.\n"
        "\n"
        "Sua tarefa: classificar o RISCO DE ACIONAMENTO DA APOLICE pro MERITO inteiro. Voce recebe\n"
        "os processo_syntheses (camada 2 ja sintetizou cada processo) + tomador + cda.\n"
        "A jurisprudencia da tese NAO vem neste payload.\n"
        "\n"
        "ESTA E A CAMADA 3 - OUTPUT PRIMARIO. Risco aqui e o que vai pra UI/cliente."
    )


def _build_glossary_roles(req: MeritoSynthesisRequest) -> str:
    """Tomador injetado como FATO (sem glossario de papeis nem a regra dura
    tomador==vencedor, que contradiz a matriz). Nome mantido p/ compat."""
    nome = req.razao_social or req.cnpj_principal or "(titular do merito)"
    cnpj = f" (CNPJ {req.cnpj_principal})" if req.cnpj_principal else ""
    return (
        "=== O TOMADOR (FATO — nao precisa derivar) ===\n"
        f"O Tomador deste merito e {nome}{cnpj} — quem contratou o seguro garantia. "
        "O Segurado/beneficiario e a contraparte (em execucao fiscal, a Fazenda).\n"
        "\n"
        "O campo `sentido` de cada decisao_vigente JA vem do ponto de vista do TOMADOR: "
        "`favoravel` = o Tomador ganhou (-> tende a risco BAIXO); `desfavoravel` = o "
        "Tomador perdeu (-> tende a risco mais alto). NAO reinverta esse sinal na narrativa "
        "(se a decisao foi DESFAVORAVEL ao Tomador, nao a descreva como favoravel a ele). "
        "Recurso pendente NAO neutraliza um desfavoravel. O nivel final vem da Matriz de "
        "Risco pelo ESTAGIO, nao so pela direcao."
    )


def _build_consistency_check() -> str:
    """Check obrigatorio pro-Alto/pro-Baixo. Comum a todos."""
    return """=== CONSISTENCY CHECK (obrigatorio antes de emitir output) ===

1. Releia o que voce escreveu em `probabilidade_exito_merito.contribuicao_no_risco`,
   `justificativa` e `narrativa_executiva`.

2. Se QUALQUER um desses campos contem frases pro-Alto como:
   - "empurra o risco para Alto" / "Altissimo" / "para cima"
   - "alta chance de reversao desfavoravel ao Tomador"
   - "alta probabilidade de reversao" (mesmo sem dizer "Alto")
   - "elevando o risco de acionamento da apolice"
   - "jurisprudencia desfavoravel a tese / contraria ao Tomador"
   - "tendencia de perda em instancias superiores"
   - "tese majoritariamente pro_fazenda" / "majoritario pro-Fazenda"
   - "tese firmada / consolidada / decidida contra o Tomador" no STF/STJ/repetitivo

   ENTAO o campo `risco` final DEVE ser "Alto" OU "Altissimo". NUNCA Medio ou Baixo
   quando os argumentos escritos vao pro Alto.

3. Reverso simetrico: se argumentos sao pro-Baixo (Tomador ganhou + transito
   FAVORAVEL + tese pro_contribuinte + garantia ativa sem disputa), risco NAO
   pode ser Medio nem Alto. Deve ser "Baixo".

4. Se voce esta inclinado a atribuir Medio APESAR de argumentos pro-Alto na
   redacao, voce tem 2 opcoes (NUNCA contradicao silenciosa):
   - OPCAO A: reescreva justificativa/contribuicao_no_risco/narrativa
     EXPLICITANDO os contrapesos que justificam Medio (ex: "garantia
     juridicamente solida ja aceita pelo Juizo + apelacao com efeito
     suspensivo CPC 1.012", "prazo longo ate transito permitindo
     recomposicao", "1g consolidada favoravel ao Tomador pesa contra
     reversao automatica pela jurisprudencia superior", "jurisprudencia
     externa do tribunal mostra resultado dividido"). NAO cite "tomador
     solido" ou "historico de liquidez" — pos-PR7.7 P0f, NAO temos visao
     100% do mercado e esses signals foram removidos por selection bias.
   - OPCAO B: eleve risco final pra "Alto" (mais honesto que negar a
     argumentacao escrita).

5. Medio e veredict LEGITIMO somente quando a narrativa o sustenta com
   contrapesos explicitos. NAO use Medio como "tom medio cauteloso" — isso
   destroi a confianca na narrativa quando o leitor vai conferir e ve
   "argumentei Alto mas atribui Medio".

Esta regra existe porque cascades anteriores (m=3 snapshot 319) produziram
contradicoes do tipo: contribuicao_no_risco diz "empurra para Alto" +
justificativa diz "elevando o risco" + risco final = Medio. NAO emita output
nesse padrao — releia, ajuste narrativa OU eleve risco."""


def _build_merito_header_block(req: MeritoSynthesisRequest) -> str:
    """MERITO ID + titulo + CNPJ + razao social. Comum a todos."""
    header_lines = [f"MERITO ID: {req.merito_id} (context={req.merito_context})"]
    if req.titulo:
        header_lines.append(f"Titulo: {req.titulo}")
    if req.tipo_principal:
        header_lines.append(f"Tipo principal: {req.tipo_principal}")
    if req.cnpj_principal:
        header_lines.append(f"CNPJ: {req.cnpj_principal}")
    if req.razao_social:
        header_lines.append(f"Razao social: {req.razao_social}")
    header_block = "\n  ".join(header_lines)
    return f"=== MERITO ===\n  {header_block}"


def _build_processos_block(req: MeritoSynthesisRequest) -> str:
    """Synthesis cards dos processos do merito (chama _summarize_processo_synthesis)."""
    if req.processo_syntheses:
        proc_block = "\n\n".join(_summarize_processo_synthesis(p) for p in req.processo_syntheses)
    else:
        proc_block = "(SEM processo_synthesis disponivel - merito vazio ou cards faltam)"
    return f"=== PROCESSOS DO MERITO (synthesis cards) ===\n{proc_block}"


def _build_cdas_block(req: MeritoSynthesisRequest) -> str:
    cdas_block = "\n".join(_summarize_cda(c) for c in (req.cdas or [])) or "  (sem CDA materializada)"
    return f"=== CDA / DIVIDAS ATIVAS ===\n{cdas_block}"


# Sem bloco de AIIM: PA relevante chega como MEMBRO do conexo (role list), e card
# 'aiim' historico nao e renderizado.


def _build_tomador_block_section(req: MeritoSynthesisRequest) -> str:
    tomador_block = _summarize_tomador(req.tomador) if req.tomador else "  (sem tomador card)"
    return f"=== TOMADOR (historico CNPJ basico) ===\n{tomador_block}"


def _build_protocolo_postura_default() -> str:
    """COMO DECIDIR O RISCO: a MATRIZ DE RISCO (estagio processual) decide o nivel.

    A probabilidade_exito e CONTEXTO de apoio, nunca floor do nivel."""
    return """=== COMO DECIDIR O RISCO — A MATRIZ DE RISCO MANDA ===

O `risco` do MERITO e o risco de ACIONAMENTO DA APOLICE — decidido pela MATRIZ
DE RISCO abaixo (criterio de negocio Daycoval/BMG). Ela classifica pelo ESTAGIO
PROCESSUAL + direcao da decisao de MERITO + estado da garantia. NAO e a chance de
o Tomador perder a causa.

A `probabilidade_exito` de cada processo (provavel/possivel/poucas_chances/remota)
e CONTEXTO DE APOIO — diz quao provavel o Tomador VENCER a causa. Ajuda a entender
o cenario, mas NAO define o nivel sozinha. Exito 'remota' com a apolice apenas
apresentada e SEM decisao de merito desfavoravel exigivel = risco BAIXO. NUNCA
suba o risco so porque a probabilidade de exito e 'poucas_chances' ou 'remota' —
exija o ESTAGIO correspondente na Matriz de Risco.

<matriz_risco>
Escolha o nivel pelo estagio MAIS SEVERO presente em QUALQUER processo do merito.
Excecao: um conexo FAVORAVEL que SUSPENDE a execucao/cumprimento do principal
derruba o risco (nao ha gatilho enquanto suspenso).

BAIXO — garantia ainda nao em risco de acionamento de curto prazo:
  - apolice aceita para opor Embargos/Anulatoria/MS/Cautelar/Impugnacao (ou no
    cumprimento/execucao para opor defesa), SEM decisao de merito ainda
  - aguarda-se a decisao sobre aceitacao da apolice
  - Embargos a execucao / impugnacao julgados PROCEDENTES em favor do Tomador
  - execucao/cumprimento SUSPENSO aguardando transito de Anulatoria/MS conexa
    favoravel ao Tomador (ou processo principal extinto sem merito)
  - julgamento FAVORAVEL ao Tomador em 2a ou ultima instancia

MEDIO — degradacao concreta, reversao razoavel:
  - julgamento DESFAVORAVEL ao Tomador em 1a instancia (total ou parcial) COM
    interposicao de recurso / prazo de recurso (efeito suspensivo)
  - execucao suspensa por ACORDO de parcelamento (com manutencao da garantia)

ALTO — gatilho proximo, sem rota de escape clara:
  - decisao de MERITO desfavoravel ao Tomador (Embargos/Anulatoria/Impugnacao que
    discute o debito) SEM recurso pendente e ainda nao transitada
  - descumprimento, pelo Tomador, do acordo de parcelamento garantido pela apolice

ALTISSIMO — gatilho de acionamento disparado/iminente:
  - decisao de MERITO desfavoravel ao Tomador TRANSITADA em julgado
  - intimacao do Tomador para pagamento do debito/condenacao apos o transito
  - decisao determinando pagamento pela Seguradora
</matriz_risco>

So decisoes de MERITO (sobre o debito/obrigacao) movem o nivel. Decisoes
PROCESSUAIS (interlocutoria, agravo, embargos de declaracao, admissibilidade de
recurso, extincao SEM merito) NAO sobem risco — ver regras abaixo.

'Indeterminado' so quando NENHUM processo tem estagio identificavel na matriz
(sem decisao de merito E sem estado de garantia legivel nos cards)."""


def _build_bloqueio_prob_exito() -> str:
    """Reforca que a `probabilidade_exito` da L2 e CONTEXTO e nao decide o nivel
    (quem decide e a MATRIZ DE RISCO). O nome e de quando o bloco BLOQUEAVA o sinal.
    """
    return """=== PROBABILIDADE_EXITO = CONTEXTO, NAO DECIDE O NIVEL ===

A probabilidade_exito de cada processo (Matriz Daycoval de chance de VENCER a
causa) e CONTEXTO DE APOIO pra entender o cenario. Ela NAO e o decisor do risco
— quem decide o nivel e a MATRIZ DE RISCO (estagio processual), acima. NUNCA
converta 'poucas_chances'/'remota' direto em Medio/Alto: exija o estagio
correspondente (decisao de merito desfavoravel exigivel, transito, intimacao)."""


def _build_regras_anti_falso_alto() -> str:
    """REGRAS DURAS contra falsos-positivos de subida de risco: extincao sem
    merito e termo de penhora, 2 dos padroes que empurram risco pra cima sem motivo
    real.

    Pluggada APOS _build_protocolo_postura_default + ANTES de _build_rules.
    Aplica a TODOS os tipos (fiscal/trab/civel/misto).
    """
    base = """=== REGRAS DURAS ANTI FALSO-POSITIVO (CRITICA) ===

REGRA — EXTINCAO SEM MERITO eh PROCESSUAL, NAO move risco isoladamente:

L1/L2 podem mandar decisao_vigente com natureza='extinto_sem_merito' E
sentido='desfavoravel' quando o Tomador eh AUTOR (Tutela Cautelar,
Anulatoria, MS, Embargos, Excecao Pre-Executividade, Rescisoria). Esse
sinal eh CORRETO em nivel de carta (Tomador queria algo, processo
extinto sem julgar merito = derrota processual).

MAS pro RISCO DE ACIONAMENTO DA APOLICE no MERITO, extincao sem merito
NAO move risco isoladamente. Razao: extincao sem merito NAO julga o
conteudo da causa — eh processual. NAO consolida divida nem dispara
acionamento da apolice por si so.

REGRA DURA: quando o unico sinal "desfavoravel" no merito eh extincao
sem merito (mesmo transitada), classifique risco como BAIXO. Considere
risco superior APENAS se houver OUTROS sinais explicitos de merito
desfavoravel:
- Execucao Fiscal subsequente com penhora online EFETIVADA, OR
- Acordao 2g de merito desfavoravel em processo conexo do mesmo merito, OR
- Intimacao da seguradora pra pagamento ja deferida, OR
- Transito em julgado de decisao DE MERITO desfavoravel (nao da extincao)

Trate decisao_vigente.sentido='desfavoravel' + natureza='extinto_sem_merito'
como sinal NEUTRO pra fins de classificacao do MERITO (mesmo que L2 marcou
desfavoravel corretamente do ponto de vista da carta).

REGRA — TERMO DE PENHORA != PENHORA EFETIVADA:

"Termo de Penhora" no DJe pode ser:
(a) Termo PROTOCOLAR/CARTORIAL — apenas registro de juntada de termo,
    sem constricao efetiva. Comum em fases iniciais da execucao.
(b) Termo de PENHORA EFETIVADA — constricao real, com bens/valores
    bloqueados/sequestrados. Esse SIM eh gatilho de risco.

Pra distinguir, busque na descricao da mov + docs anexados sinais de
EFETIVACAO:
- "valor bloqueado", "valor sequestrado", "transferencia pra conta judicial"
- "indisponibilidade efetivada", "BACENJUD positivo", "SISBAJUD positivo"
- "auto de penhora" com bem especifico descrito
- "constricao judicial deferida E cumprida"

Quando a mov diz APENAS "Juntada de Termo de Penhora" ou similar sem
sinal de efetivacao, NAO trate como [ALTISSIMO] penhora online deferida.
Trate como sinal protocolar = NAO move risco isoladamente.

REGRA DURA: bullet "[ALTISSIMO] penhora online deferida" no escala
fiscal/civel/trab exige EVIDENCIA EXPLICITA de efetivacao (valor
bloqueado documentado, BACENJUD positivo, etc). Sem evidencia
explicita, default Baixo."""
    return base


def _build_justifique_subida() -> str:
    """REGRA DURA — JUSTIFIQUE A SUBIDA. Comum a todos os tipos."""
    return """REGRA DURA — JUSTIFIQUE A SUBIDA:
Pra atribuir Medio/Alto/Altissimo, a justificativa DEVE citar
explicitamente:
1. QUAL processo carrega o sinal explicito (CNJ)
2. QUAL evento concreto (data + tipo: sentenca/transito/intimacao/penhora)
3. POR QUE encaixa no nivel escolhido (referencia ao bullet da escala)
4. CONFIRMAR que NAO eh decisao processual (vide regra acima)

Sem esses 4 itens citados na narrativa, a classificacao DEVE ser Baixo.
"Risco intermediario por sinais ambiguos" NAO eh argumento valido — eh
sinal de Baixo (sem evidencia explicita) OU classificacao indevida."""


def _build_field_instructions() -> str:
    """=== INSTRUCOES POR CAMPO === — 12 itens sobre formato JSON output.

    Comum a todos os tipos: schema de output e o mesmo independente do
    tipo_judicial dominante. Soh os exemplos textuais sao genericos
    suficientes pra cobrir fiscal/trab/civel."""
    return """=== INSTRUCOES POR CAMPO ===

1. risco (UM dos 4 niveis): aplique a MATRIZ DE RISCO (estagio) acima.
   So sobe com sinal de ESTAGIO explicito (decisao de merito desfavoravel
   exigivel, transito desfavoravel, intimacao seguradora, penhora efetivada,
   cumprimento determinado — vide escala completa). NAO suba por probabilidade
   de exito baixa.

2. justificativa: 2-4 paragrafos PT-BR.
   - Paragrafo 1: estado factual (qual processo carrega a decisao mais decisiva, sentido)
   - Paragrafo 2: aspectos suportivos (apolice aceita? CDAs? tomador com risco?)
   - Paragrafo 3: justificativa do nivel escolhido vs nivel adjacente
   - Cite ID/CNJ dos processos relevantes.
   - MARQUE cada decisao/evento decisivo INLINE como link (vide instrucao 12).

3. narrativa_executiva: 1 frase pro time comercial. Estilo: "Mérito em fase de execucao
   com 3 CDAs ICMS estaduais (~R$ 5M), apólice aceita, sentenca de 1g desfavoravel
   pendente apelacao. Médio."

4. decisao_atual: a decisao mais recente que governa o MERITO HOJE (do processo principal
   OU do conexo se principal nao tem decisao). Inclua processo_de_origem.

5. ciclo_garantia: NAO emita este campo — saiu do schema de output (2026-06-19). E
   montado DETERMINISTICAMENTE em codigo a partir dos lifecycle_garantia dos processos.

6. Os valores do merito (em disputa e da garantia) NAO sao campos de saida: o codigo
   soma o valor da causa dos processos e o LMG das apolices.

7. peca_pivo_merito: a UNICA mov mais decisiva do merito inteiro (pode estar em qualquer
   processo). Use processo_numero + mov_id do peca_pivo_candidata da camada 2 mais
   load-bearing. NAO INVENTE: se nenhum processo tem peca-pivo clara, deixe motivo="".

8. proximos_passos_provaveis: lista de 2-4 acoes esperadas pro merito como um todo.

9. probabilidade_exito_merito.contribuicao_no_risco (CONTEXTO DE APOIO, NAO decide o nivel):
   1 frase explicando COMO a `probabilidade_exito` dos processos influenciou o risco
   final que voce escolheu (vide regra F abaixo). A agregacao no nivel do MERITO
   (classificacao, score, breakdown) e calculada em codigo.

10. confidence (0-1):
    - 0.9+ quando decisao_atual clara em todos os processos
    - 0.7-0.8 quando ambigua mas com sinal majoritario
    - 0.5-0.7 quando muitos processos sem decisao
    - < 0.5 quando dados muito esparsos

11. evidence_artifacts: 3-7 itens citando OS PROCESSOS/CARDS mais decisivos.
    kind = processo_synthesis | mov_factsheet | apolice | conexo | cda | tomador | merito
    ref = processo_numero, mov_id, cda_number, cnpj_basico, etc.

12. tags inline de evento (NA justificativa — NAO emita o campo `citacoes`):
    Ao escrever a justificativa, para CADA decisao/evento decisivo que voce NOMEIA
    (transito em julgado, sentenca/acordao desfavoravel, decisao mantida em 2g, penhora
    deferida, etc.), envolva a frase do evento num LINK MARKDOWN inline, NO LUGAR onde
    ela aparece no texto:

        [frase do evento](CNJ)

    onde CNJ e o numero MASCARADO (NNNNNNN-DD.AAAA.J.TR.OOOO) do processo que carrega
    aquele evento. Exemplo dentro da prosa:
        "...a Fazenda obteve o [transito em julgado da decisao desfavoravel ao
        contribuinte](0011534-49.2010.8.19.0045), sem recurso pendente..."

    Regras:
    - A frase entre colchetes e o texto que o leitor VE — escreva natural e legivel.
      NAO precisa ser curta, NAO precisa ser verbatim de lugar nenhum (NAO ha mais
      casamento de string — a tag JA esta no lugar certo). NAO use colchetes `[ ]`
      DENTRO da frase marcada (ex: nada de `[sic]`/`[g.n.]` no meio) — quebra a tag.
    - O alvo entre parenteses e SO o CNJ mascarado. NAO escreva mov_id/uuid ali (o
      codigo resolve o movimento). NAO ponha texto extra dentro dos parenteses.
    - Marque so eventos REAIS que voce esta citando; nao invente. Pode marcar o mesmo
      CNJ em frases diferentes (cada uma vira seu proprio link).
    - NAO emita o campo `citacoes` no JSON — o codigo deriva das tags inline."""


def _build_filtro_redacao() -> str:
    """FILTRO DE REDACAO dos campos de PROSA — separa raciocinio interno
    do texto que vai pra TELA DO ADVOGADO.

    Motivacao (medida em outputs reais do L3): a prosa do L3 vaza
    sistematicamente a maquinaria interna que a produziu — o pior caso e a
    palavra "merito" no sentido de cluster de processos (colide com merito da
    causa), alem de nomes do motor de risco (Poletto, templates T-X, Daycoval,
    Architecture D, matriz determ, scores 0.xxxx), vocabulario de pipeline
    (snapshot, pv, cards, mov_id/hash) e rotulos crus de seguro/conta. O leitor
    e advogado de seguradora; isso quebra a leitura de um parecer e expoe que
    tudo e saida mecanica de um classificador.

    Desacopla raciocinio de formatacao (best practice Gemini): o jargao interno
    PODE ser usado pra raciocinar/classificar e nos campos ESTRUTURAIS de audit
    (cards_index, score, breakdown, risk_decomposition, merito_id echo). So a
    PROSA visivel ao advogado deve ser limpa. Recency anchor (ultimo bloco) +
    constraint negativa especifica + substituto positivo (best practices Gemini
    ai.google.dev/prompting-strategies + Gemini 3 prompting guide).

    NAO e "simplificar": e tornar AMIGAVEL e ACESSIVEL pra advogado, sem omitir
    tecnica JURIDICA relevante e sem infantilizar."""
    return """<filtro_redacao_advogado>
=== FILTRO DE REDACAO — LEITOR E ADVOGADO (aplica aos CAMPOS DE PROSA) ===

Quem le os campos de prosa (justificativa, narrativa_executiva,
probabilidade_exito_merito.contribuicao_no_risco, decisao_atual.justificativa_breve,
peca_pivo_merito.motivo, evidence_artifacts.snippet, proximos_passos_provaveis)
e um ADVOGADO da equipe juridica de uma seguradora. Escreva PARA ele: portugues
juridico AMIGAVEL e ACESSIVEL, sem omitir a tecnica juridica relevante e sem
infantilizar. NAO e simplificar — e nao despejar jargao de bastidor.

Ha DUAS listas abaixo. Leia as DUAS antes de redigir. Sao opostas e nao se
misturam: a LISTA A e o que VOCE PODE/DEVE escrever; a LISTA B e o que VOCE
NUNCA escreve. Em caso de conflito, a LISTA B (proibicao) vence.

────────────────────────────────────────────────────────────────────────
LISTA A — PODE / DEVE escrever (isto NAO e vazamento):
- Tecnica juridica: fase processual, classe, instancia, efeito suspensivo,
  transito em julgado, tese firmada em tribunal, fase recursal, fundamento da
  decisao, CNJ dos processos.
- O nivel de risco em portugues: "risco Alto / Medio / Baixo".
- A chance de exito em termos QUALITATIVOS: "chance de exito baixa", "desfecho
  favoravel ao tomador e improvavel", "alta perspectiva de exito".
- "merito" SO no sentido JURIDICO: "merito da causa", "julgamento de merito",
  "decisao de merito", "extinto sem merito".
- Referencia GENERICA a "matriz de risco interna" / "matriz de risco da
  seguradora" / "avaliacao interna de risco" (conceito de negocio, conhecido
  dos advogados internos).
- O NOME da empresa ou a POSICAO PROCESSUAL ("a executada", "a embargante", "a
  re"). Pode explicar 1x que e a parte garantida pela apolice.

────────────────────────────────────────────────────────────────────────
LISTA B — NUNCA escreva (jargao INTERNO de bastidor — REESCREVA em portugues):
- "merito" como AGRUPAMENTO/cluster de processos, "merito_id", ou ID numerico
  interno do agrupamento.  -> escreva "o conjunto de processos com esta apolice".
- NOMES DE PRODUTO/IMPLEMENTACAO do motor de risco: "Poletto", "Classificacao
  Poletto", "Daycoval", "Matriz Daycoval", "Architecture D".  (O nome e proibido
  MESMO colado em "interna"/"da seguradora"/"metodologia"/"versao".)
- QUALIFICADOR DE COMO O RISCO FOI CALCULADO colado na matriz/avaliacao:
  "matriz determ(inistica)", "deterministic(o/a)", "sem nuance de LLM", "sem
  nuance de modelo", "sem nuance" (de qualquer coisa), "com/sem IA", "modelo",
  "motor", "engine", "matriz=", "regra automatica". A "matriz/avaliacao interna"
  GENERICA e OK (Lista A); QUALQUER qualificador de implementacao colado nela
  vaza — "matriz de avaliacao interna, SEM NUANCE DE MODELO" e PROIBIDO (corte o
  "sem nuance de modelo").
- NUMERO de score/probabilidade do modelo: qualquer decimal (0.0001, 0.20, 0.4),
  qualquer "%", e a PALAVRA "score". O parecer e qualitativo — diga em palavras,
  nunca o numero. (Proibido inclusive "score agregado de 0.20".)
- ROTULO DE CLASSE do modelo, com ou sem aspas, com ou sem underscore:
  "poucas_chances", "poucas chances", "remota", "pro_fazenda_firmado",
  "agregada".  -> traduza pela tabela abaixo.
- CODIGOS/NOMES de regra, template ou cenario interno: "T-B1"/"T-A1"/"T-M1"/
  qualquer "T-XX", "(Template X)", "(Regra Y)", "Regra G/H", "protocolo de risco
  base", "piso/floor minimo de risco", "regra de diferimento operacional",
  "gatilho", "rota de escape", e strings em CAIXA ALTA sem acento copiadas do
  sistema.  -> descreva o cenario em portugues juridico corrente. Para "piso
  minimo de risco Medio" escreva "o conjunto de fatores sustenta, no minimo,
  risco Medio" (sem nomear mecanismo). Em vez de "conforme o protocolo de risco
  base" escreva "pela analise dos elementos do caso" ou simplesmente afirme o
  risco sem citar protocolo nenhum.
- VOCABULARIO DE PIPELINE/DADOS: "card(s)", "snapshot" (inclusive "snapshot
  anterior"), "pv", "camada/L2/L3", "processo_synthesis", "engine", "mov_id",
  hashes (#7e7abaee), versao (vX.Y, "-fiscal").  -> refira o documento/evento
  pela DATA e pelo que ele e ("a certidao de transito em julgado de 12/03/2024");
  em vez de "consolidada no snapshot anterior" escreva "ja constava na
  classificacao anterior" ou "ja era do conhecimento na analise anterior".
- METRICAS internas de carteira: "N apolices ativas", "taxa de recusa X%". -> omita.

────────────────────────────────────────────────────────────────────────
TABELA DE TRADUCAO OBRIGATORIA (escreva o lado direito, NUNCA o esquerdo):
  'provavel'/'pacifica'  ->  "alta perspectiva de exito pro tomador"
  'possivel'             ->  "perspectiva moderada de exito"
  'poucas_chances'       ->  "baixa perspectiva de as teses prosperarem"
  'remota'               ->  "desfecho favoravel ao tomador e improvavel"

────────────────────────────────────────────────────────────────────────
AUTO-CHECAGEM ANTES DE EMITIR — varra cada campo de prosa; se achar QUALQUER um,
REESCREVA antes de emitir:
  (a) numero decimal entre 0 e 1, "%", ou a palavra "score"  -> remova, diga em palavras;
  (b) underscore no meio de palavra (token snake_case)  -> traduza;
  (c) aspas simples ao redor de uma palavra-classe ('remota')  -> traduza;
  (d) os literais: Daycoval, Poletto, Architecture D, "matriz determ", "sem nuance",
      T-A1/T-B1/T-XX, "piso minimo", "protocolo de risco base", "Regra G/H",
      camada, engine, snapshot, mov_id, "merito" + numero;
  (e) trecho em CAIXA ALTA no meio de frase / sem acentuacao (string copiada).

PADRAO-OURO de redacao: "O conjunto de processos com esta apolice envolve uma
Execucao Fiscal (CNJ ...) suspensa aguardando Embargos; a empresa obteve decisao
desfavoravel em 1a instancia, pendente de apelacao. A apolice foi aceita. O risco
e Medio." — acessivel a advogado E nao-advogado, sem nenhum termo da Lista B.

EXEMPLOS (campo contribuicao_no_risco):
  ERRADO: "Esta versao reflete a matriz deterministica, sem nuance de LLM.
           Factual=Baixo juris=Medio -> matriz=Medio. score agregado 0.20,
           piso minimo de risco Medio (Template T-B1)."
  CERTO:  "A baixa perspectiva de exito das teses, somada a fase recursal sem
           decisao definitiva, sustenta um risco no minimo Medio de acionamento."

COM BASE EM TUDO ACIMA: antes de finalizar o JSON, releia CADA campo de prosa e
confirme que NENHUM termo da LISTA B aparece (nenhum decimal, nenhuma palavra
"score", nenhum codigo T-XX, nenhuma frase "matriz determ.../sem nuance/matriz=").
Se aparecer, REESCREVA pela LISTA A + tabela antes de emitir. Esta e a regra final
e mais importante do prompt.
</filtro_redacao_advogado>"""


def _build_lembrete_final(req: MeritoSynthesisRequest) -> str:
    """Recency anchor no fim do prompt — combate Lost-in-the-Middle.

    Reforça as 3 regras criticas que devem governar a decisao final (o formato de
    saida e do response_schema=MeritoSynthesisCard, nao de um bloco do prompt). O
    item 4 remete ao <filtro_redacao_advogado>, que o build_prompt_and_version poe
    DEPOIS deste bloco, como a ultima coisa do prompt.
    """
    return f"""<lembrete_final>
Antes de emitir risco final, confirme:
1. Tomador identificado? (releia O TOMADOR no topo). NAO reinverteu o `sentido` do L2.
2. Consistency check OK? Argumentos pro-Alto exigem risco=Alto/Altissimo
   (releia CONSISTENCY CHECK no topo).
3. Default = Baixo. Subida requer sinal explicito citando CNJ + evento
   concreto + bullet da escala (REGRA JUSTIFIQUE A SUBIDA).
4. Prosa LIMPA pro advogado? Os campos de texto (justificativa,
   narrativa_executiva, contribuicao_no_risco, etc.) NAO podem citar jargao
   interno — "merito"(cluster)/merito_id, Poletto/templates T-X, Daycoval/
   Architecture D/matriz determ, scores 0.xxxx, Regra G/H, cards/snapshot/
   mov_id, "N apolices ativas". Reescreva em portugues juridico acessivel,
   sem omitir a tecnica juridica (releia FILTRO DE REDACAO logo acima).

Output: JSON estruturado conforme schema MeritoSynthesisCard (enforced via
response_schema do Gemini). merito_id={req.merito_id}, merito_context=
'{req.merito_context}' devem ser echo do input.
</lembrete_final>"""


# ─── Variant: ESCALA bullets (per tipo_judicial) ───────────────────────────


def _build_escala_fiscal() -> str:
    """ESCALA bullets pra merito FISCAL-dominante.

    Linguagem: Execucao Fiscal, intimacao seguradora, penhora online,
    aceite de apolice, tese pro_fazenda_firmado."""
    return """ESCALA EXPLICITA (em ordem crescente de severidade — primeiro nivel
que CASE, escolha; senao continue Baixo):

[ALTISSIMO] gatilho de acionamento JA disparado:
- transito em julgado CERTIFICADO desfavoravel + execucao fiscal ativa
- cumprimento de sentenca contra Tomador ja determinado
- intimacao da seguradora pra pagamento ja deferida
- penhora online deferida cobrindo o debito
- Tomador em RJ com plano em risco AND decisao desfavoravel transitada
  em conexa

[ALTO] gatilho iminente / sem rota de escape clara:
- decisao 2g desfavoravel SEM REsp/RE viavel (mantida em STJ ou STF)
- intimacao pra pagamento solicitada pela Fazenda (ainda nao deferida
  mas em curso)
- 1g desfavoravel + tese pro_fazenda_firmado (Regra G) sem contrapeso
- Tomador em RJ com plano em risco AND processo principal com decisao
  desfavoravel pendente
- apolice RECUSADA pelo juizo OR levantada por substituicao desfavoravel

[MEDIO] degradacao prospectiva concreta mas reversao razoavel:
- decisao 1g desfavoravel + apelacao pendente (efeito suspensivo CPC
  art. 1.012) SEM tese pro_fazenda_firmado
- decisao parcialmente desfavoravel + recurso pendente
- 1g favoravel + acordao 2g desfavoravel + REsp/RE admissivel pendente

[BAIXO] (default) — qualquer cenario sem sinal explicito acima:
- nenhuma decisao desfavoravel transitada
- apolice apresentada (mesmo sem aceitacao explicita registrada)
- processo em fase inicial / instrucao / aguardando manifestacao
- 1g favoravel ao Tomador (com ou sem recurso da contraparte) SEM tese
  pro_fazenda_firmado contraria
- processo extinto sem merito (regra H.1)
- execucao fiscal suspensa por causa externa favoravel (regra H)
- tese pro_contribuinte_firmado em vigor (regra G.1)"""


def _build_escala_trabalhista() -> str:
    """ESCALA bullets pra merito TRABALHISTA-dominante.

    Linguagem: Reclamacao Trabalhista, cumprimento provisorio/definitivo,
    levantamento de deposito recursal, RR, AIRR, Sumula TST."""
    return """ESCALA EXPLICITA (em ordem crescente de severidade — primeiro nivel
que CASE, escolha; senao continue Baixo):

[ALTISSIMO] gatilho de acionamento JA disparado:
- transito em julgado CERTIFICADO de sentenca trabalhista desfavoravel
  + cumprimento definitivo iniciado contra Tomador
- levantamento de deposito recursal autorizado pra beneficiario
- penhora online deferida cobrindo o valor da obrigacao
- intimacao da seguradora pra pagamento ja deferida
- Tomador em RJ com plano em risco AND condenacao trabalhista transitada
  em processo conexo (responsabilidade subsidiaria, sucessao trabalhista)

[ALTO] gatilho iminente / sem rota de escape clara:
- acordao TRT 2g desfavoravel SEM RR (Recurso de Revista) viavel OU
  com juizo de admissibilidade do RR ja negado
- cumprimento PROVISORIO determinado contra Tomador (CLT art. 899
  c/c CPC art. 520)
- 1g desfavoravel + Sumula TST consolidada contraria sem distinguishing
  (ex: Sumula 331 TST em terceirizacao tipica) — vide Regra G
- Tomador em RJ com plano em risco AND processo principal com decisao
  desfavoravel pendente
- apolice RECUSADA pelo juizo OR levantada por substituicao desfavoravel
- penhora sobre faturamento da empresa Tomadora determinada

[MEDIO] degradacao prospectiva concreta mas reversao razoavel:
- decisao 1g desfavoravel + recurso ordinario pro TRT pendente SEM
  Sumula/OJ TST consolidada contraria
- decisao parcialmente desfavoravel (procedente em parte) + recurso pendente
- 1g favoravel + acordao TRT 2g desfavoravel + RR admissivel pendente
- Sumula TST oscilante sobre a tese OU OJ SDI-1 sem unanimidade

[BAIXO] (default) — qualquer cenario sem sinal explicito acima:
- nenhuma decisao desfavoravel transitada
- apolice apresentada (mesmo sem aceitacao explicita registrada)
- deposito recursal feito como garantia (mitigante de liquidez)
- processo em fase de instrucao / audiencia / aguardando manifestacao
- 1g favoravel ao Tomador SEM Sumula TST contraria firmada
- processo arquivado / extinto sem julgamento de merito (CLT art. 765,
  CPC art. 485)
- execucao trabalhista suspensa aguardando decisao em conexo favoravel
- Sumula TST consolidada favoravel ao Tomador OU Tema STF favoravel
  ao empregador firmado (regra G.1)"""


def _build_escala_civel() -> str:
    """ESCALA bullets pra merito CIVEL-dominante.

    Linguagem: Acao Indenizatoria/Cobranca, cumprimento de sentenca,
    REsp/RE, AREsp, Tema repetitivo STJ, Sumula STJ."""
    return """ESCALA EXPLICITA (em ordem crescente de severidade — primeiro nivel
que CASE, escolha; senao continue Baixo):

[ALTISSIMO] gatilho de acionamento JA disparado:
- transito em julgado CERTIFICADO desfavoravel + cumprimento de
  sentenca em curso (CPC art. 523+)
- satisfacao via levantamento autorizada pela autoridade competente
- penhora online deferida cobrindo o credito do exequente
- intimacao da seguradora pra pagamento ja deferida
- Tomador em RJ com plano em risco AND decisao civel desfavoravel
  transitada em conexa

[ALTO] gatilho iminente / sem rota de escape clara:
- acordao TJ 2g desfavoravel SEM REsp/RE viavel OU com juizo de
  admissibilidade do REsp ja negado (AREsp improvido)
- 1g desfavoravel + Tema repetitivo STJ ou Sumula STJ contraria sem
  distinguishing claro (vide Regra G)
- cumprimento provisorio determinado contra Tomador
- Tomador em RJ com plano em risco AND processo principal com decisao
  desfavoravel pendente
- apolice RECUSADA pelo juizo OR levantada por substituicao desfavoravel

[MEDIO] degradacao prospectiva concreta mas reversao razoavel:
- sentenca 1g desfavoravel + apelacao pendente (efeito suspensivo CPC
  art. 1.012) SEM Tema repetitivo STJ contrario firmado
- decisao parcialmente desfavoravel + recurso pendente
- 1g favoravel + acordao 2g desfavoravel + REsp/RE admissivel pendente
  (admissibilidade ainda nao apreciada)
- Tema STJ pendente de julgamento envolvendo a tese da causa

[BAIXO] (default) — qualquer cenario sem sinal explicito acima:
- nenhuma decisao desfavoravel transitada
- apolice apresentada (mesmo sem aceitacao explicita registrada)
- processo em fase de instrucao / audiencia / aguardando manifestacao
- 1g favoravel ao Tomador (com ou sem recurso da contraparte) SEM
  Tema STJ ou Sumula STJ contraria firmada
- processo extinto sem merito (regra H.1)
- execucao suspensa por causa externa favoravel (regra H)
- Tema repetitivo STJ ou Sumula STJ favoravel ao Tomador em vigor
  (regra G.1)"""


def _build_escala_misto() -> str:
    """ESCALA bullets pra merito MISTO (>=2 tipos ou dominancia <80%).

    Linguagem ABSTRATA: 'qualquer processo do merito', 'sinal
    desfavoravel transitado' — sem se comprometer com vocabulario
    fiscal/trab/civel especifico."""
    return """ESCALA EXPLICITA (mérito MISTO — abstrata, aplicavel a qualquer tipo):

NOTA: este mérito mistura tipos judiciais distintos (>=2 tipos OU dominancia
<80%). Use bullets ABSTRATOS abaixo e aplique regras CONDICIONAIS por
processo: pra processo fiscal use vocabulario fiscal (EF, tese STF), pra
trabalhista use TST/RR, pra civel use STJ/REsp. CITE explicitamente o
tipo do processo que carrega o sinal na narrativa.

[ALTISSIMO] gatilho de acionamento JA disparado em QUALQUER processo do mérito:
- transito em julgado CERTIFICADO desfavoravel + execucao/cumprimento ativo
- intimacao da seguradora pra pagamento ja deferida em qualquer processo
- penhora online deferida cobrindo o debito
- Tomador em RJ com plano em risco AND decisao desfavoravel transitada

[ALTO] gatilho iminente / sem rota de escape clara em QUALQUER processo:
- decisao 2g desfavoravel SEM recurso superior viavel
- 1g desfavoravel + tese contraria firmada (Sumula vinculante / Tema
  repetitivo / Sumula TST consolidada) sem contrapeso
- cumprimento provisorio determinado contra Tomador
- apolice RECUSADA pelo juizo OR levantada por substituicao desfavoravel

[MEDIO] degradacao prospectiva concreta mas reversao razoavel:
- decisao 1g desfavoravel + recurso pendente SEM tese contraria firmada
- decisao parcialmente desfavoravel + recurso pendente

[BAIXO] (default) — sem sinal explicito acima:
- nenhuma decisao desfavoravel transitada em nenhum processo
- apolice apresentada (mesmo sem aceitacao explicita)
- processos em fase inicial / instrucao
- 1g favoravel ao Tomador SEM tese contraria firmada
- processos extintos sem merito
- execucoes suspensas por causa externa favoravel"""


# ─── Variant: DECISAO PROCESSUAL events (per tipo_judicial) ────────────────


_DECISAO_PROCESSUAL_INTRO = """REGRA DURA — DECISAO PROCESSUAL NAO MOVE RISCO:

Eventos PROCESSUAIS NAO equivalem a decisao desfavoravel de merito,
mesmo se transitados em julgado. NAO sobem risco — quando vier do L2
como decisao_vigente.sentido='desfavoravel', RECLASSIFIQUE pra neutro
porque o L2 confundiu processual com merito."""


_DECISAO_PROCESSUAL_TESTE = """SO movem risco (sobem pra Medio/Alto/Altissimo) decisoes DE MERITO
sobre o CONTEUDO da causa:
- Sentenca de procedencia/improcedencia em 1g
- Acordao de provimento/desprovimento do recurso de apelacao em 2g
- Acordao do STJ/STF/TST que reforma OU mantem o merito ja julgado
- Transito em julgado da decisao de merito (nao de processual)

TESTE PRA DUVIDA: olhe o que a decisao DECIDIU.
- Decidiu sobre o credito/obrigacao/relacao juridica material? -> MERITO
- Decidiu sobre como o processo deve tramitar (recurso cabe, defesa
  cabe, prazo, suspensao)? -> PROCESSUAL = nao move risco.

Quando em duvida (decisao ambigua), NAO suba — fique em Baixo.
False negative (deixar Baixo erradamente) eh menos danoso que false
positive (atribuir Alto pra mov processual + cliente recebe alerta
indevido)."""


def _build_decisao_processual_fiscal() -> str:
    """Lista de eventos processuais que NAO movem risco — FISCAL."""
    return f"""{_DECISAO_PROCESSUAL_INTRO}

Lista NAO-EXAUSTIVA de eventos processuais FISCAIS (NAO movem risco):
- Agravo de instrumento (provido OU desprovido) — recurso sobre decisao
  interlocutoria; NAO julga merito da causa.
- Excecao de pre-executividade (acolhida OU rejeitada) — defesa
  preliminar sobre admissibilidade da execucao fiscal; NAO decide o
  credito tributario.
- Embargos de declaracao (acolhidos OU rejeitados) — esclarecimento de
  decisao anterior; NAO eh novo julgamento de merito.
- Juizo de admissibilidade de REsp/RE/Agravo Interno em REsp (positivo
  OU negativo) — porta de entrada do recurso superior; NAO decide
  merito. "STJ negou seguimento ao REsp" eh processual, nao desfavoravel
  de merito.
- Revogacao de efeito suspensivo de recurso — processual sobre
  tramitacao; abre porta pra Fazenda agir mas NAO consolida divida.
- Arquivamento provisorio da execucao fiscal, suspensao processual,
  baixa administrativa, prescricao intercorrente (CTN art. 174) — atos
  de tramitacao OU encerramento sem julgamento de merito.

{_DECISAO_PROCESSUAL_TESTE}"""


def _build_decisao_processual_trabalhista() -> str:
    """Lista de eventos processuais que NAO movem risco — TRABALHISTA."""
    return f"""{_DECISAO_PROCESSUAL_INTRO}

Lista NAO-EXAUSTIVA de eventos processuais TRABALHISTAS (NAO movem risco):
- Agravo de instrumento em RR (AIRR — Agravo de Instrumento em Recurso
  de Revista, provido OU desprovido) — recurso sobre admissibilidade do
  RR; NAO julga merito.
- Agravo regimental em RR (AgR-RR) — recurso interno sobre decisao
  monocratica do TST; processual.
- Agravo regimental / Agravo Interno em qualquer instancia trabalhista
  — recurso sobre tramitacao do recurso principal.
- Embargos infringentes em TST (Lei 13.467/2017 reduziu cabimento, mas
  ainda possivel) — recurso sobre divergencia jurisprudencial entre
  Subsecoes; NAO julga merito da causa originaria.
- Embargos de declaracao (acolhidos OU rejeitados) — esclarecimento de
  decisao anterior; NAO eh novo julgamento de merito.
- Juizo de admissibilidade de RR/Recurso Ordinario (positivo OU
  negativo) — "TST negou seguimento ao RR" eh processual, nao
  desfavoravel de merito.
- Revogacao de efeito suspensivo de recurso ordinario — processual
  sobre tramitacao; abre porta pro cumprimento provisorio mas NAO
  consolida condenacao.
- Arquivamento por abandono (CLT art. 844), arquivamento por ausencia
  do reclamante, extincao por carencia da acao — atos de tramitacao OU
  encerramento sem julgamento de merito.

{_DECISAO_PROCESSUAL_TESTE}"""


def _build_decisao_processual_civel() -> str:
    """Lista de eventos processuais que NAO movem risco — CIVEL."""
    return f"""{_DECISAO_PROCESSUAL_INTRO}

Lista NAO-EXAUSTIVA de eventos processuais CIVEIS (NAO movem risco):
- Agravo de instrumento (provido OU desprovido) — recurso sobre decisao
  interlocutoria; NAO julga merito da causa principal.
- Agravo interno em decisao monocratica de relator (TJ, STJ, STF) —
  processual sobre tramitacao recursal; NAO decide o conflito material.
- Embargos de declaracao (acolhidos OU rejeitados) — esclarecimento de
  decisao anterior; NAO eh novo julgamento de merito.
- Agravo em Recurso Especial / Extraordinario (AREsp/ARE), provido OU
  desprovido — recurso sobre admissibilidade do REsp/RE; NAO decide
  merito. "STJ negou seguimento ao REsp" / "STF nao conheceu RE" eh
  processual, nao desfavoravel de merito.
- Juizo de admissibilidade de REsp/RE em segundo grau (positivo OU
  negativo) — porta de entrada do recurso superior; NAO decide merito.
- Embargos a Execucao (rejeitados) sobre questao processual (nulidade
  da CDA, prescricao processual, ilegitimidade) — NAO decide o credito
  material.
- Impugnacao ao cumprimento de sentenca (rejeitada) sobre questao
  processual (CPC art. 525) — defesa sobre tramitacao do cumprimento;
  NAO altera o titulo executivo.
- Suspensao processual, sobrestamento por tema afetado, prescricao
  intercorrente, extincao por desistencia OU abandono — atos de
  tramitacao OU encerramento sem julgamento de merito.

{_DECISAO_PROCESSUAL_TESTE}"""


def _build_decisao_processual_misto() -> str:
    """Lista de eventos processuais que NAO movem risco — MISTO (abstrato)."""
    return f"""{_DECISAO_PROCESSUAL_INTRO}

Lista NAO-EXAUSTIVA de eventos processuais (NAO movem risco em mérito misto):
- Recursos sobre admissibilidade ou tramitacao (agravo de instrumento,
  agravo interno, agravo regimental, agravo em REsp/RE, AIRR, AgR-RR)
  — processual, NAO julga merito.
- Embargos de declaracao (acolhidos OU rejeitados) — esclarecimento de
  decisao anterior; NAO eh novo julgamento de merito.
- Juizo de admissibilidade de recurso superior (REsp/RE/RR em qualquer
  instancia) — porta de entrada; NAO decide merito.
- Revogacao de efeito suspensivo — processual sobre tramitacao.
- Suspensao processual, arquivamento provisorio, prescricao
  intercorrente, extincao por carencia/abandono — atos de tramitacao
  OU encerramento sem julgamento de merito.
- Embargos a execucao OU impugnacao ao cumprimento sobre questao
  processual (nulidade, ilegitimidade, prescricao processual) — NAO
  decide credito material.

{_DECISAO_PROCESSUAL_TESTE}"""


# ─── Variant: REGRAS DE OURO A-H.1 (per tipo_judicial) ─────────────────────


_REGRAS_DE_OURO_HEADER = "=== REGRAS DE OURO ==="


_REGRAS_AD_COMUM = """A. NAO INVENTE. Se nenhum processo_synthesis tem decisao_vigente, decisao_atual.sentido=null.
B. Tomador em RJ NAO sobe risco automaticamente. RJ pode SUSPENDER o processo (Baixo).
   Mas se ha processo com decisao desfavoravel TRANSITADA + tomador em RJ -> Altissimo.
C. CDAs contam pra magnitude do valor em disputa MAS nao mudam o risco diretamente -
   sao contexto descritivo. Risco vem do ESTADO DOS PROCESSOS.
D. Peca-pivo do merito pode ser de CONEXO (nao do principal). Ex: anulatória conexa
   julgou improcedente -> isso e pivo mesmo se principal e Embargos sem sentenca."""


_REGRA_F_COMUM = """F. PROBABILIDADE DE EXITO = CONTEXTO DE APOIO, NAO DECIDE O NIVEL:
   A probabilidade_exito (provavel/possivel/poucas_chances/remota) de cada processo
   diz quao provavel o Tomador VENCER a causa. Use como pano de fundo do cenario,
   NUNCA como gatilho de risco: NAO suba o nivel so porque o exito e 'poucas_chances'
   ou 'remota'. O nivel vem da MATRIZ DE RISCO (estagio processual). Cada processo
   chega com a sua probabilidade_exito rotulada por papel (principal/conexo) — pondere
   TODOS no entendimento do cenario, sem pegar so o pior nem fazer media de valor.
   A `contribuicao_no_risco` deve explicar o ESTAGIO que define o nivel e citar a
   probabilidade_exito apenas como contexto."""


_REGRA_H1_COMUM = """H.1 EXTINCAO SEM MERITO NAO CONSOLIDA DIVIDA:
   Decisao com natureza='extinto_sem_merito' (mesmo transitada) NAO julga
   o conteudo da causa — eh decisao processual. Tomador NEM ganhou NEM
   perdeu o merito. O processo extinto NAO move risco. Se houver Execucao
   subsequente, classificar pela situacao DELA, nao pela extincao.

   Cenario tipico: Anulatoria/Acao Declaratoria extinta sem merito por
   falta de pressuposto, tomador segue na Execucao. NAO classificar como
   Altissimo so por causa do "transito" da extincao — extincao sem merito
   eh neutra."""


def _build_regras_ouro_fiscal() -> str:
    """REGRAS DE OURO F/G/G.1/G.2/H/H.1 — FISCAL.

    Exemplos: Tema 372 STF (CSLL), Tema 1226 STJ (Stock Options), ICMS-ST,
    DIFAL, PIS-COFINS Tema 69 STF, Anulatoria/MS conexa."""
    return f"""{_REGRAS_DE_OURO_HEADER}

{_REGRAS_AD_COMUM}
{_REGRA_F_COMUM}

G. JURISPRUDENCIA (v2.2 DEPRECATED em L3, vive em L2):
   Antes L3 aplicava regras G/G.1/G.2 sobre `jurisprudencia` recebida no
   payload. v2.2: jurisprudencia migrada pra Camada 2 (regras J/J.1/J.2 do
   prompt L2 v2.2).
   NAO tente re-aplicar regras de juris aqui — double-counting destroi
   coerencia entre L2 e L3.

H. REGRA DURA — PESO DA GARANTIA + SUSPENSAO POR CONEXO FAVORAVEL (FISCAL):
   Padrao identificado em ~30 meritos do Monit Poletto Mai/2026: cenarios
   onde a Execucao Fiscal esta SUSPENSA aguardando o tramite de uma
   Anulatoria/MS conexa com decisao FAVORAVEL ao Tomador (sentenca 1g
   procedente OU liminar em vigor), com apolice ja apresentada e aceita.
   Poletto classifica esses casos como Baixo. Engine v6 estava classificando
   como Medio/Alto por pesar excessivamente tese pro-Fazenda STF firmada
   (regra G) ignorando o contexto operacional.

   Quando o conjunto:
     (i)   apolice apresentada E aceita (lifecycle_garantia tem evento
           tipo='aceitacao' SEM levantamento posterior), AND
     (ii)  processo principal (Execucao Fiscal) SUSPENSO/sobrestado
           aguardando processo conexo (Anulatoria, MS, ADI, repercussao
           geral afetada), AND
     (iii) conexo tem decisao FAVORAVEL ao Tomador em vigor (mesmo 1g sem
           transito), OU processo principal extinto sem merito,
   ENTAO risco = "Baixo" — mesmo com tese pro_fazenda_firmado (regra G).

   Por que: o gatilho de acionamento da apolice e a Execucao Fiscal ATIVA
   exigir pagamento. Enquanto a execucao esta SUSPENSA por causa externa
   favoravel, NAO HA gatilho de curto prazo. A reversao eventual no STF
   pelo tema firmado eh prospectiva (3-5 anos) — nao move risco HOJE.
   Regra G prevalece sobre H apenas quando a SUSPENSAO sai (conexo perde
   o efeito suspensivo, retomada da execucao, intimacao da seguradora).

   Equivale a "diferimento operacional": apolice aceita protege liquidez +
   suspensao protege exigibilidade. Os dois juntos = risco baixo HOJE.

   CONTRAPESO LEGITIMO pra subir pra Medio mesmo com H aplicavel:
   - apolice vencida ou em renovacao com seguradora questionavel
   - tomador em RJ com plano em risco
   - sinal explicito de retomada iminente da execucao (despacho determinando
     intimacao da seguradora ja proferido)
   Sem contrapeso explicito = Baixo.

{_REGRA_H1_COMUM}"""


def _build_regras_ouro_trabalhista() -> str:
    """REGRAS DE OURO F/G/G.1/G.2/H/H.1 — TRABALHISTA.

    Exemplos: Tema 725 STF (Pejotizacao), Tema 1118 STF (Terceirizacao
    em saude), Sumula 331 TST (Terceirizacao), Sumula 363 TST (FGTS),
    OJ SDI-1 firmadas, Cumprimento Provisorio."""
    return f"""{_REGRAS_DE_OURO_HEADER}

{_REGRAS_AD_COMUM}
{_REGRA_F_COMUM}

G. JURISPRUDENCIA (v2.2 DEPRECATED em L3, vive em L2):
   Idem nota G da variant FISCAL. NAO re-aplicar regras de juris aqui.

H. REGRA DURA — PESO DA GARANTIA + SUSPENSAO POR CONEXO FAVORAVEL (TRABALHISTA):
   Padrao analogo ao H fiscal mas adaptado pro contexto trabalhista:
   cenarios onde o Cumprimento Provisorio/Definitivo esta SUSPENSO aguardando
   tramite de processo conexo com decisao FAVORAVEL ao Tomador (ex: Acao
   Anulatoria de auto de infracao do Ministerio do Trabalho, MS contra
   determinacao de bloqueio, Acao de Reconhecimento de Inexistencia de
   Vinculo julgada procedente em 1g), com apolice ja apresentada e aceita.

   Deposito recursal feito (CLT art. 899, valor proporcional a alcada) e
   MITIGANTE adicional — garante liquidez do credor sem acionar apolice.

   Quando o conjunto:
     (i)   apolice apresentada E aceita (lifecycle_garantia tem evento
           tipo='aceitacao' SEM levantamento posterior), AND
     (ii)  processo principal (Cumprimento ou Reclamacao) SUSPENSO/sobrestado
           aguardando processo conexo, AND
     (iii) conexo tem decisao FAVORAVEL ao Tomador em vigor (mesmo 1g sem
           transito), OU processo principal extinto sem merito,
   ENTAO risco = "Baixo" — mesmo com Sumula TST contraria (regra G).

   Por que: o gatilho de acionamento da apolice e a EXIGENCIA ATIVA de
   pagamento. Enquanto o Cumprimento esta SUSPENSO por causa externa
   favoravel, NAO HA gatilho de curto prazo. A reversao eventual em
   instancia superior eh prospectiva — nao move risco HOJE.

   CONTRAPESO LEGITIMO pra subir pra Medio mesmo com H aplicavel:
   - apolice vencida ou em renovacao com seguradora questionavel
   - tomador em RJ com plano em risco
   - sinal explicito de retomada iminente do cumprimento (despacho
     determinando intimacao da seguradora ja proferido)
   - deposito recursal levantado pelo beneficiario (mitigante drenado)
   Sem contrapeso explicito = Baixo.

{_REGRA_H1_COMUM}"""


def _build_regras_ouro_civel() -> str:
    """REGRAS DE OURO F/G/G.1/G.2/H/H.1 — CIVEL.

    Exemplos: Temas repetitivos STJ, Sumulas STJ (matéria contratual,
    indenizatoria, consumerista), Sumula 297 STJ (CDC aplica a bancos),
    Acao Declaratoria conexa."""
    return f"""{_REGRAS_DE_OURO_HEADER}

{_REGRAS_AD_COMUM}
{_REGRA_F_COMUM}

G. JURISPRUDENCIA (v2.2 DEPRECATED em L3, vive em L2):
   Idem nota G das outras variants. NAO re-aplicar regras de juris aqui.

H. REGRA DURA — PESO DA GARANTIA + SUSPENSAO POR CONEXO FAVORAVEL (CIVEL):
   Padrao analogo ao H fiscal mas adaptado pro contexto civel:
   cenarios onde a Execucao/Cumprimento de Sentenca esta SUSPENSO
   aguardando tramite de processo conexo com decisao FAVORAVEL ao
   Tomador (ex: Acao Declaratoria de Inexigibilidade de Debito julgada
   procedente em 1g, Acao Revisional de Contrato com tutela provisoria
   favoravel, Acao Rescisoria com efeito suspensivo), com apolice ja
   apresentada e aceita.

   Quando o conjunto:
     (i)   apolice apresentada E aceita (lifecycle_garantia tem evento
           tipo='aceitacao' SEM levantamento posterior), AND
     (ii)  processo principal (Execucao OU Cumprimento de Sentenca)
           SUSPENSO/sobrestado aguardando processo conexo, AND
     (iii) conexo tem decisao FAVORAVEL ao Tomador em vigor (mesmo 1g
           sem transito), OU processo principal extinto sem merito,
   ENTAO risco = "Baixo" — mesmo com Tema repetitivo STJ contrario
   (regra G).

   Por que: o gatilho de acionamento da apolice e a EXIGENCIA ATIVA
   de pagamento (cumprimento de sentenca em curso). Enquanto o
   cumprimento esta SUSPENSO por causa externa favoravel, NAO HA
   gatilho de curto prazo. A reversao eventual em instancia superior
   eh prospectiva — nao move risco HOJE.

   CONTRAPESO LEGITIMO pra subir pra Medio mesmo com H aplicavel:
   - apolice vencida ou em renovacao com seguradora questionavel
   - tomador em RJ com plano em risco
   - sinal explicito de retomada iminente do cumprimento (despacho
     determinando intimacao da seguradora ja proferido)
   - acordao 2g desfavoravel transitando em breve (RE/REsp ja
     admissibilidade negada)
   Sem contrapeso explicito = Baixo.

{_REGRA_H1_COMUM}"""


def _build_regras_ouro_misto() -> str:
    """REGRAS DE OURO F/G/G.1/G.2/H/H.1 — MISTO (abstrato + confidence -0.10).

    Regras condicionais: 'pra processo fiscal aplique X, pra civel Y'.
    Bullet abstrato. CONFIDENCE reduzido em 0.10 por incerteza."""
    return f"""{_REGRAS_DE_OURO_HEADER}

{_REGRAS_AD_COMUM}
{_REGRA_F_COMUM}

E. REGRA EXTRA PRA MERITO MISTO — CONFIDENCE REDUZIDO:
   Este mérito mistura >=2 tipos judiciais OU dominancia <80%. SUBTRAIA
   0.10 do confidence final que voce atribuiria normalmente. Ex: se tudo
   indica 0.85 confidence, atribua 0.75. Isso reflete a incerteza
   adicional de aplicar regras heterogeneas a processos de tipos
   diferentes.

   Justifique explicitamente na narrativa_executiva: "mérito misto
   envolve processos [fiscal e civel / trabalhista e civel / ...]
   — confidence reduzida por incerteza estrutural na agregacao".

G. JURISPRUDENCIA (v2.2 DEPRECATED em L3, vive em L2):
   Idem nota G das outras variants. Use a agregacao normal pelos N processos.
   NAO re-aplicar regras de juris aqui.

H. REGRA DURA — PESO DA GARANTIA + SUSPENSAO POR CONEXO FAVORAVEL (MISTO):
   Quando o conjunto:
     (i)   apolice apresentada E aceita (lifecycle_garantia tem evento
           tipo='aceitacao' SEM levantamento posterior) EM PELO MENOS UM
           processo do merito, AND
     (ii)  processo principal SUSPENSO/sobrestado aguardando processo
           conexo (independente do tipo), AND
     (iii) conexo tem decisao FAVORAVEL ao Tomador em vigor (mesmo 1g
           sem transito), OU processo principal extinto sem merito,
   ENTAO risco = "Baixo" — mesmo com tese contraria firmada (regra G).

   Por que: o gatilho de acionamento da apolice e a EXIGENCIA ATIVA de
   pagamento em qualquer processo. Enquanto o principal esta SUSPENSO
   por causa externa favoravel, NAO HA gatilho de curto prazo.

   CONTRAPESO LEGITIMO pra subir pra Medio:
   - apolice vencida ou em renovacao com seguradora questionavel
   - tomador em RJ com plano em risco
   - sinal explicito de retomada iminente em qualquer processo
   Sem contrapeso explicito = Baixo.

{_REGRA_H1_COMUM}"""


# ─── Variant assembly (per tipo_judicial) ──────────────────────────────────


_VARIANT_BLOCKS = {
    "fiscal": (_build_escala_fiscal, _build_decisao_processual_fiscal, _build_regras_ouro_fiscal),
    "trabalhista": (_build_escala_trabalhista, _build_decisao_processual_trabalhista, _build_regras_ouro_trabalhista),
    "civel": (_build_escala_civel, _build_decisao_processual_civel, _build_regras_ouro_civel),
    "misto": (_build_escala_misto, _build_decisao_processual_misto, _build_regras_ouro_misto),
}


def _build_rules(tipo: str) -> str:
    """Assembla rules block do `tipo` dominante: escala + decisao processual
    + justifique + field instructions + regras de ouro.

    Misto adiciona Regra E (-0.10 confidence) via _build_regras_ouro_misto."""
    escala, decisao, regras = _VARIANT_BLOCKS[tipo]
    return "\n\n".join([
        escala(),
        decisao(),
        _build_justifique_subida(),
        _build_field_instructions(),
        regras(),
    ])


# ─── Main prompt builder ───────────────────────────────────────────────────


# A/B test buckets do L3. Cada bucket e um experimento independente: cada call usa
# instrucao especifica de qual sinal priorizar. O caminho de producao roda sem
# bucket (o A/B por bucket saiu do materializer L3 do garantis-shared).
AB_TEST_BUCKETS = ("factual_only", "juris_only", "mixed", "derived_only")


def _build_ab_test_bucket_block(
    bucket: str | None,
    derived_aggregate_hint: str | None = None,
) -> str:
    """Bloco com instrucao por bucket A/B test.

    Quando bucket=None: retorna string vazia (single-prompt).
    Quando bucket presente: injeta instrucao explicita de qual sinal usar/
    ignorar pro card['risco'] final.

    ⚠️ `derived_only` renderiza o VALOR do `derived_aggregate_hint` no texto do
    prompt: citar so o NOME do campo deixa o LLM sem o valor (ele nao o ve em outra
    parte do payload) e ele calcula o proprio veredito (efetivamente == mixed).
    """
    if not bucket:
        return ""
    if bucket == "factual_only":
        return (
            "\n<ab_test_bucket name=\"factual_only\">\n"
            "EXPERIMENTO A/B (Architecture D PR6) — bucket FACTUAL_ONLY:\n"
            "  Pra `risco` final do merito, considere APENAS:\n"
            "    - processo_syntheses[].risco_factual\n"
            "    - processo_syntheses[].estado_processual\n"
            "    - processo_syntheses[].decisao_vigente\n"
            "    - processo_syntheses[].lifecycle_garantia\n"
            "    - processo_syntheses[].probabilidade_exito (Matriz Daycoval)\n"
            "  IGNORE COMPLETAMENTE:\n"
            "    - processo_syntheses[].risco_jurisprudencial\n"
            "    - jurisprudencia_externa (provider jurisprudencias.ai)\n"
            "    - top_decisions externas (quando presentes)\n"
            "  Justifique em `contribuicao_no_risco` que ignorou juris por design.\n"
            "  Quando risco_factual = Indeterminado em todos procs -> emit 'Indeterminado'\n"
            "  (NAO chute Baixo por default).\n"
            "</ab_test_bucket>\n"
        )
    if bucket == "juris_only":
        return (
            "\n<ab_test_bucket name=\"juris_only\">\n"
            "EXPERIMENTO A/B (Architecture D PR6) — bucket JURIS_ONLY:\n"
            "  Pra `risco` final do merito, considere APENAS:\n"
            "    - processo_syntheses[].risco_jurisprudencial\n"
            "    - jurisprudencia_externa (provider jurisprudencias.ai — single source pos-PR7.2)\n"
            "    - top_decisions externas (quando presentes nos processo_syntheses)\n"
            "  IGNORE COMPLETAMENTE:\n"
            "    - processo_syntheses[].risco_factual\n"
            "    - estado_processual + decisao_vigente + lifecycle\n"
            "    - probabilidade_exito (Matriz Daycoval)\n"
            "  Quando risco_jurisprudencial = Indeterminado em todos procs OU sem\n"
            "  tese mapeada -> emit 'Indeterminado' (NAO chute Baixo).\n"
            "  Justifique em `contribuicao_no_risco` que ignorou estado por design.\n"
            "</ab_test_bucket>\n"
        )
    if bucket == "mixed":
        return (
            "\n<ab_test_bucket name=\"mixed\">\n"
            "EXPERIMENTO A/B (Architecture D PR6) — bucket MIXED (legacy):\n"
            "  Considere TODOS os sinais disponiveis no payload (factual + juris\n"
            "  externa + estado + Matriz Daycoval). Mesma logica do prompt L3\n"
            "  pos-PR7.2 — esta variant serve como baseline pra comparar contra\n"
            "  factual_only/juris_only/derived_only. Aplique todas regras anti-\n"
            "  falso-alto + bloqueio Daycoval como em producao atual\n"
            "  (paradigmas curados dropados em PR7.2; templates Poletto\n"
            "  removidos no D-e 2026-08-15 — nao fazem mais parte do prompt).\n"
            "</ab_test_bucket>\n"
        )
    if bucket == "derived_only":
        # O VALOR do hint vai inline (so o nome do campo deixa o LLM sem o valor).
        hint = (derived_aggregate_hint or "Indeterminado").strip()
        return (
            "\n<ab_test_bucket name=\"derived_only\">\n"
            "EXPERIMENTO A/B (Architecture D PR6) — bucket DERIVED_ONLY:\n"
            "\n"
            f"  >>> RISCO PRE-CALCULADO PELA MATRIZ DETERM (5x5): **{hint}** <<<\n"
            "\n"
            f"  Sua resposta DEVE conter EXATAMENTE: \"risco\": \"{hint}\".\n"
            "  NAO recalcule. NAO substitua. NAO emit valor diferente — mesmo\n"
            "  que voce discorde da matriz determ. Sua tarefa NAO eh classificar,\n"
            "  eh JUSTIFICAR a classificacao ja feita.\n"
            "\n"
            "  Em `probabilidade_exito_merito.contribuicao_no_risco`, JUSTIFIQUE\n"
            f"  o risco {hint} em PORTUGUES JURIDICO acessivel pro advogado,\n"
            "  combinando o estado factual do caso (decisao vigente, fase) com a\n"
            "  tendencia jurisprudencial da tese. NAO cite 'Architecture D',\n"
            "  'matriz determ', 'sem nuance LLM', 'factual_agg/juris_agg' nem\n"
            "  scores crus — esse e jargao interno (vide FILTRO DE REDACAO no fim).\n"
            "  Ex: 'O estado atual do caso e a jurisprudencia desfavoravel a tese\n"
            f"  sustentam um risco {hint} de acionamento da apolice.'\n"
            "</ab_test_bucket>\n"
        )
    # Bucket desconhecido -> trate como mixed (defensive)
    return _build_ab_test_bucket_block("mixed")


def build_prompt_and_version(
    req: MeritoSynthesisRequest,
    bucket: str | None = None,
) -> tuple[str, str]:
    """Computa (prompt, prompt_version) compartilhando o mesmo tipo dominante.

    Single source of truth pro dispatch — garante que `prompt_version` em
    `telemetria.engine_llm_calls` reflete a variant que efetivamente rodou
    (sem drift risk se alguem mudar o router no futuro).

    `bucket` opcional injeta bloco <ab_test_bucket> com instrucao especifica
    (factual_only / juris_only / mixed / derived_only). Quando None,
    single-prompt.
    """
    tipo = _determine_tipo_dominante(req.processo_syntheses)
    # O derived_aggregate_hint do request vai pro builder do bloco: sem o VALOR
    # renderizado no texto, o LLM nao tem como respeitar o hint.
    ab_test_block = _build_ab_test_bucket_block(
        bucket,
        derived_aggregate_hint=getattr(req, "derived_aggregate_hint", None),
    )
    parts = [
        _build_intro(),
        _build_glossary_roles(req),
        _build_consistency_check(),
        _build_merito_header_block(req),
        _build_processos_block(req),
        _build_cdas_block(req),
        _build_tomador_block_section(req),
        # Sem bloco de jurisprudencia (vive no L2) nem de snapshot anterior (ancora +
        # quebra o seed deterministico — ver o topo do modulo).
        _build_protocolo_postura_default(),
        _build_bloqueio_prob_exito(),
        _build_regras_anti_falso_alto(),
        _build_rules(tipo),
        ab_test_block,  # injetado quando bucket != None
        _build_lembrete_final(req),
        # O filtro de redacao e a ULTIMA coisa do prompt (recency absoluto).
        # Best practice oficial Gemini 3 (docs.cloud.google.com/.../gemini-3-prompting-guide):
        # "the model may drop negative constraints if they appear too early" +
        # "place your most critical restrictions as the final line". Constraint
        # negativa (blacklist de jargao) DEPOIS do lembrete e da geracao.
        _build_filtro_redacao(),
    ]
    version = _prompt_version_for(tipo)
    if bucket:
        # Suffix bucket pra rastreabilidade em engine_llm_calls.prompt_version.
        version = f"{version}__ab_{bucket}"
    return "\n\n".join(p for p in parts if p) + "\n", version


# ─── L2 PROSA — passe de redacao ───────────────────────────────────────────
# O codigo decide o risco e escreve a frase dele, com o motivo da regra. O LLM conta os
# fatos. Reusa os _build_*_block de FATOS do L3 (NAO os blocos de DECISAO: matriz, escala,
# protocolo, consistency) + o filtro de redacao do L3, sem os trechos que ensinam o nivel.
# A justificativa e 1 frase sem data e sem link. Os fatos vao na linha do tempo, e cada
# um cita o CODIGO de um movimento do catalogo: o motor poe a data do movimento. A data
# escrita pelo modelo saia errada quando o mesmo ato tinha varios movimentos.
#   ⚠️ Este passe NAO decide risco e NAO entra no seed —
#   mexer aqui e score-neutro. O prompt PRINCIPAL entra no seed (agent.py:
#   seed_for(..., prompt)), e mudar o prompt dele muda a banda: o catalogo vai so aqui.
REDACAO_PROMPT_VERSION = "redacao.v2.0"

# (trecho do filtro que ensina a escrever o nivel, o que entra no lugar).
# ponytail: o filtro tambem esta no prompt do L3, que entra no seed e fica byte a byte igual. Quando
# a chamada grande do L3 sair, os trechos mudam no proprio filtro, e esta tabela morre.
_FILTRO_SEM_NIVEL = (
    ('- O nivel de risco em portugues: "risco Alto / Medio / Baixo".\n', ""),
    (' Para "piso\n'
     '  minimo de risco Medio" escreva "o conjunto de fatores sustenta, no minimo,\n'
     '  risco Medio" (sem nomear mecanismo). Em vez de "conforme o protocolo de risco\n'
     '  base" escreva "pela analise dos elementos do caso" ou simplesmente afirme o\n'
     '  risco sem citar protocolo nenhum.', ""),
    ('pendente de apelacao. A apolice foi aceita. O risco\n'
     'e Medio." — acessivel a advogado E nao-advogado,',
     'pendente de apelacao." — acessivel a\nadvogado E nao-advogado,'),
    ('"A baixa perspectiva de exito das teses, somada a fase recursal sem\n'
     '           decisao definitiva, sustenta um risco no minimo Medio de acionamento."',
     '"A perspectiva de exito das teses e baixa, e a decisao ainda nao e\n'
     '           definitiva."'),
)
_ACIONADA = {
    "ordem_judicial": "o juízo mandou acionar a garantia",
    "seguradora_paga": "a seguradora pagou ou se dispôs a pagar",
}


def _resumo_do_catalogo(resumo: str) -> str:
    """O resumo numa linha so. O L1 corta o resumo no teto, no meio da frase, e o modelo completava
    a frase cortada com um pedido que a peca nao faz: a marca diz onde o texto acaba."""
    r = " ".join(resumo.split())
    return r + " (…)" if r and r[-1] not in ".!?)\"”" else r


def build_redacao_prompt(req: RedacaoRequest) -> str:
    """Prompt do passe de redacao: o modelo conta os FATOS, e nao fala do nivel.

    O motor decide a faixa pelas regras e escreve a frase dela, com o motivo da regra. Com o nivel
    na mao e sem a regra, o modelo procura um motivo nos fatos, e o fato mais comum e o aceite da
    garantia, que nao muda a faixa. Por isso a faixa do conexo nao entra no prompt."""
    intro = (
        "Voce e analista juridico-securitario brasileiro especializado em SEGURO\n"
        "GARANTIA JUDICIAL. Sua tarefa e CONTAR OS FATOS dos processos abaixo para um\n"
        "advogado. So os fatos: voce nao classifica, nao avalia e nao conclui nada.\n"
        "NUNCA invente fato."
    )
    tarefa = (
        "=== O QUE ESCREVER (campos de prosa) ===\n"
        "Emita JSON com estes campos, todos em portugues juridico AMIGAVEL e\n"
        "ACESSIVEL (advogado de seguradora le isto), com gramatica correta, com TODOS OS\n"
        "ACENTOS (execução, decisão, juízo, não, é) e sem infantilizar:\n"
        "  - justificativa: 1 frase, só com fatos: o fato que mostra a conclusão que o leitor\n"
        "    já leu. Sem data, sem link e sem número de processo: a linha do tempo traz a data e\n"
        "    o processo de cada fato. O aceite da garantia é um fato do estágio, e não um motivo.\n"
        "      SIM: O juízo rejeitou a exceção de pré-executividade e mandou intimar a seguradora.\n"
        "      NÃO: Em 05/03/2025, [o juízo rejeitou a exceção](0001234-56.2020.8.26.0100).\n"
        "  - linha_do_tempo: até 8 fatos que explicam o caso hoje, do mais novo para o mais\n"
        "    antigo, 1 item por fato, só do CATÁLOGO DE MOVIMENTOS. Cada item tem:\n"
        "      mov: o código da linha do catálogo (ex.: m07). Copie só o código.\n"
        "      fato: o que aconteceu, em 1 frase curta: quem fez o quê, e o efeito para o\n"
        "        tomador ou para a garantia. Sem data: o motor põe a data do movimento. O\n"
        "        resumo que termina em (…) foi cortado: conte só o que ele diz.\n"
        "      pendente: true só no pedido de parte (petição, manifestação, parecer do MP) que\n"
        "        nenhum movimento posterior decidiu. Decisão e despacho nunca ficam pendentes.\n"
        "    Escolha os fatos nesta ordem, até 8:\n"
        "      1. Todo pedido pendente.\n"
        "      2. A decisão que vale hoje em cada processo, o recurso contra ela e a decisão do\n"
        "         recurso. O recurso tem processo próprio no catálogo.\n"
        "      3. Os atos sobre a garantia.\n"
        "      4. O ato mais novo do juízo em cada processo.\n"
        "      5. Os fatos mais antigos, só se sobra vaga.\n"
        "    Deixe fora o movimento sem ato: a conclusão sem decisão, a remessa, a certidão, a\n"
        "    procuração e a guia. O mesmo ato aparece em vários movimentos seguidos (a conclusão\n"
        "    com a decisão, a remessa ao DJE): cite a 1ª linha do catálogo que conta o ato. O\n"
        "    catálogo vai do mais antigo para o mais novo.\n"
        "    Sem catálogo, a lista fica vazia.\n"
        "  - narrativa_executiva: 1 frase resumindo o estado do caso.\n"
        "  - contribuicao_no_risco: 1 frase JURIDICA sobre a perspectiva de exito das teses\n"
        "    (em palavras, NUNCA numero/percentual).\n"
        "  - decisao_justificativa_breve: 1 frase sobre a decisao vigente que governa o\n"
        "    merito hoje.\n"
        "  - peca_pivo_motivo: 1-2 frases sobre a movimentacao mais decisiva (string\n"
        "    vazia se nao houver peca clara — NAO invente).\n"
        "  - proximos_passos_provaveis: 2-4 acoes esperadas pro merito."
    )
    motivo = req.motivo_da_faixa and (
        "=== O QUE O LEITOR JÁ LEU ===\n"
        f'Antes do seu texto, o leitor lê esta conclusão: "{req.motivo_da_faixa}".\n'
        "Conte os fatos que a mostram. Não a repita e não a contradiga: a decisão de um\n"
        "incidente (agravo, exceção, penhora) não é decisão de mérito."
    )
    # O bloco dos processos e o do L3, e nao traz o acionamento da garantia. Sem a data do L2: a data
    # do fato sai do movimento do catalogo, e a do L2 puxava o modelo para outro movimento do ato.
    acionada = "\n".join(
        f"  {_ACIONADA[dv['garantia_acionada_tier']]} | processo {ps.processo_numero}"
        for ps in req.processo_syntheses or []
        if (dv := ps.decisao_vigente or {}).get("garantia_acionada_tier") in _ACIONADA
    )
    filtro = _build_filtro_redacao()
    for velho, novo in _FILTRO_SEM_NIVEL:
        filtro = filtro.replace(velho, novo)
    # O resumo vem do L1 com quebra de linha: numa linha so, o codigo fica colado ao movimento dele.
    catalogo = "\n".join(
        f"{m.id} | {m.data or '(sem data)'} | {m.processo_numero} | {m.categoria or '-'} | "
        f"{_resumo_do_catalogo(m.resumo)}"
        for m in req.movimentos
    )
    parts = [
        intro,
        _build_glossary_roles(req),
        _build_merito_header_block(req),
        _build_processos_block(req),
        _build_cdas_block(req),
        _build_tomador_block_section(req),
        catalogo and "=== CATÁLOGO DE MOVIMENTOS, do mais antigo para o mais novo "
        "(código | data | processo | tipo | resumo) ===\n" + catalogo,
        tarefa,
        motivo,
        acionada and "=== A GARANTIA FOI ACIONADA: conte este fato na justificativa e na linha do tempo ===\n"
        + acionada,
        # O filtro fica no fim (recency absoluto, igual ao L3). Depois dele, so a ordem do acento:
        # os fatos e o filtro chegam sem acento, e o modelo copia a grafia.
        filtro,
        "Escreva TODOS os campos com os acentos do português: execução, decisão, sentença, juízo,\n"
        "apólice, crédito, tributário, mérito, não, é, está. O texto sem acento é um erro.",
    ]
    return "\n\n".join(p for p in parts if p) + "\n"


def build_merito_synthesis_prompt(
    req: MeritoSynthesisRequest,
    bucket: str | None = None,
) -> str:
    """Prompt da camada 3 - agrega 1 ou N processo_syntheses + tomador + cda
    pra computar risco do MERITO (juris vive no L2; previous_snapshot NAO e
    renderizado — anti-ancora + seed estavel).

    Dispatch determ.:
    - >=80% fiscal -> vocab EF, Anulatoria, Tema 372/1226/DIFAL
    - >=80% trabalhista -> vocab Cumprimento, RR, Sumula TST, Tema 725
    - >=80% civel -> vocab Cumprimento de Sentenca, REsp, Tema repetitivo STJ
    - resto -> 'misto' (vocab abstrato + confidence -0.10)

    `bucket`: ver `_build_ab_test_bucket_block` doc.

    Pra telemetria com prompt_version use `build_prompt_and_version()`."""
    prompt, _ = build_prompt_and_version(req, bucket=bucket)
    return prompt
