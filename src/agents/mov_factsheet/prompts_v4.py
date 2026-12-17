"""Prompt v4 (G10) — a LLM extrai FATOS NEUTROS de uma movimentação.

Porte do contrato congelado do redesign do L1, validado end-to-end por um piloto
zero-deploy.

DIFERENÇA CENTRAL vs v3.1: SEM fundação-do-Tomador. A LLM não sabe (nem precisa) quem
é o cliente — ela relata QUEM está em cada polo e O QUE aconteceu, de forma neutra. O
julgamento (favorável/desfavorável) é derivado em código depois (`derivacoes.py`).

O que o prompt APOSENTA (mote — viraram código em `derivacoes`, NÃO re-introduzir aqui):
  - `<regra_polos>` inteira → `polo_do_tomador` / injeção-de-papel do provider.
  - `<regra_recursos>` (metade-mapeamento) → `SENTIDO_RECURSO` (recorrente × provido).
  - `<regra_extincao_sem_merito>` → `SENTIDO_EXTINCAO` (lado × motivo_extincao).
  - `<regra_titularidade>` / fundação-do-Tomador (`bloco_fundacao`) → fora do passe.
  - a suspensão de segurança → `instrumento_cautelar` no `derivacoes`.

O que FICA: framing neutro · injeção seletiva de vocab por família (fiscal/trab/cível) ·
regras de EXTRAÇÃO dos 6 fatos crus novos · precisão Lei 8.437 (não rotular MS/liminar
genérica como suspensão de segurança) · taxonomia tipo_doc · rendering de docs
(reutilizado de `prompts.py` — comportamento único). Semântica por campo vive no
response_schema (`schemas_v4` descriptions).
"""
from __future__ import annotations

import re
from typing import Any

from .fundacao import TAXONOMIA_TIPO_DOC
from .prompts import _summarize_doc
from .schemas import DocAnexado, MovInput, ProcessoContext

# ── Caps v4.4 (decisão do Elton: "SEM LIMITE primeiro — qualidade > custo") ──
# Sem cap de docs/mov nem por doc (o v3.1 tinha): TODOS os docs entram, governados por um
# ORÇAMENTO por unidade (guarda de janela do modelo, não economia). Sem cap o input
# multiplica várias vezes — custo MEDIDO e aceito pela decisão.
# TRAVA DE CORPO — o corte de `agent.py::_sem_corpo`, o único que o lê (import lazy, no
# mesmo bloco de `schemas_v4`/`derivacoes`). O racional (por que 60) está em
# `agent.py`. A trava é incondicional: não há flag que a desligue.
CORPO_MIN_CHARS = 60


_V4_MOV_TEXT_CAP = 200_000        # snippet da mov (publicação pode trazer inteiro teor)
_V4_DOC_TEXT_CAP = 1_000_000      # teto por doc (janela; casa com o fetch do shared)
_V4_DOCS_BUDGET = 2_000_000       # orçamento agregado de docs por unidade (~500k tokens)

# ── Perfil de leitura por Tipo de doc ─────────────────────────────────────
# Resolve o timeout do L1 em docs grandes (demonstrativo de centenas de páginas →
# estoura TIMEOUT_LAYER1_S). NÃO é dup (memory digesto-ocr-text-dup = falso alarme).
# 2 perfis:
#   peça (substantivo: petição/sentença/acórdão/decisão...) → ler COMPLETO
#         (peça > CHUNK_SIZE é chunkada antes, em `chunking.py`; aqui mantém a janela).
#   evidência (doc GRANDE >200k sem título legal — tipicamente tabular:
#         demonstrativo/planilha/NFe) → HEAD+TAIL (natureza+valor no cabeçalho,
#         totais no fim, miolo = bulk omitido).
# Regra BARATA (sem LLM): keyword legal no título → peça (vence, petição grande
# NÃO é evidência); senão doc >200k chars → evidência; senão peça (default).
_DOC_EVIDENCIA_HEAD = 50_000
_DOC_EVIDENCIA_TAIL = 30_000
_EVIDENCIA_MIN_CHARS = 200_000    # doc SEM título legal e > isto = tabular/bundle.
                                  # CHARS (não páginas): é o input do LLM que conta.
                                  # Alinha com o tamanho seguro/chunk de 200k.

_RE_DOC_PECA = re.compile(
    r"PETI[CÇ][AÃ]O|INICIAL|SENTEN[CÇ]A|AC[OÓ]RD[AÃ]O|DECIS[AÃ]O|DESPACHO|"
    r"EMBARGOS|CONTESTA[CÇ][AÃ]O|RECURSO|AGRAVO|APELA[CÇ][AÃ]O|MANIFESTA[CÇ][AÃ]O|"
    r"PARECER|VOTO|IMPUGNA[CÇ][AÃ]O|R[EÉ]PLICA|CONTRARRAZ[OÕ]ES",
    re.IGNORECASE,
)


def _doc_reading_profile(d: DocAnexado) -> str:
    """'peca' (ler completo) | 'evidencia' (head+tail). Conservador: default peça."""
    if _RE_DOC_PECA.search(f"{d.titulo or ''} {d.tipo or ''}"):
        return "peca"  # peça explícita vence — petição grande NÃO é evidência
    return "evidencia" if len(d.text_content or "") > _EVIDENCIA_MIN_CHARS else "peca"


def _evidencia_head_tail(text: str) -> str:
    """Head+tail de evidência tabular: cabeçalho (natureza+valor) + fim (totais);
    miolo por-NFe omitido com marcador explícito (no silent cap)."""
    if len(text) <= _DOC_EVIDENCIA_HEAD + _DOC_EVIDENCIA_TAIL:
        return text
    omit = len(text) - _DOC_EVIDENCIA_HEAD - _DOC_EVIDENCIA_TAIL
    return (
        text[:_DOC_EVIDENCIA_HEAD]
        + f"\n\n[... documento de EVIDÊNCIA tabular: ~{omit:,} chars do miolo "
        "omitidos (início e fim preservados — natureza/valor no cabeçalho, "
        "totais no fim) ...]\n\n"
        + text[-_DOC_EVIDENCIA_TAIL:]
    )


def _render_doc_body(doc: DocAnexado | None, txt: str, cap: int) -> str:
    """Corpo do doc com o MESMO perfil de leitura do ramo 1A (builder principal):
    evidência tabular grande → head+tail (o sinal está nas pontas); peça → completo
    até o cap de janela. Sem doc anexado (fallback pro snippet da mov) → cap simples.

    Os ramos 1D (órfão) e 1X (doc_incerto) passam por aqui pelo mesmo motivo do 1A: ler
    100% (`txt[:cap]`) de um doc tabular grande (ex.: bundle de NF-e que substancia um
    AIIM) estoura o TIMEOUT_LAYER1_S. O chunk de PEÇA grande
    (`chunking.split_large_peca_variants`) roda pré-dispatch em todos os ramos.
    """
    if doc is not None and _doc_reading_profile(doc) == "evidencia":
        return _evidencia_head_tail(txt)
    return txt[:cap]


# Vocab por família — NEUTRO (relata as partes típicas; NÃO diz quem é "o cliente").
# Injeção seletiva: só o bloco da família da mov entra no prompt.
VOCAB_FAMILIA = {
    "fiscal": (
        "CONTEXTO FISCAL/TRIBUTÁRIO: discute exigibilidade de crédito tributário (CDA). "
        "Partes típicas: Fazenda/PGFN/Município (exequente, polo ATIVO na execução fiscal) "
        "vs contribuinte.\n"
        "- Em Execução Fiscal o contribuinte é EXECUTADO (polo passivo); em Embargos/"
        "Anulatória/MS/Repetitório ele é AUTOR (polo ativo).\n"
        "- Em EMBARGOS/ANULATÓRIA/MS (contribuinte é AUTOR): 'inexigibilidade do crédito'/"
        "'nulidade da CDA'/'prescrição' acolhida => natureza='procedente' (mérito), NÃO "
        "extinto_sem_merito.\n"
        "- EXCEÇÃO DE PRÉ-EXECUTIVIDADE (defesa DENTRO da Execução Fiscal): se ACOLHIDA "
        "extinguindo a execução => natureza='extinto_sem_merito' + motivo_extincao "
        "('terminativa' p/ prescrição/ilegitimidade) — NUNCA 'procedente' (o autor da EF é "
        "a Fazenda). Acolhimento parcial ou rejeição => natureza='interlocutoria'.\n"
        "- suspensão da exigibilidade (art. 151 CTN: depósito/parcelamento/liminar do "
        "contribuinte) => instrumento_cautelar='suspensao_exigibilidade_ctn'.\n"
        "- suspensão de SEGURANÇA (Lei 8.437, requerida pela Fazenda à presidência do "
        "tribunal) => instrumento_cautelar='suspensao_seguranca'.\n"
        "- extinção por PAGAMENTO/quitação (art. 924 II) => natureza='extinto_sem_merito', "
        "motivo_extincao='satisfacao'."
    ),
    "trabalhista": (
        "CONTEXTO TRABALHISTA: reclamante (empregado, polo ATIVO) vs reclamada (empresa, "
        "polo PASSIVO).\n"
        "- reclamação 'procedente' = pedido do empregado(autor) acolhido. Recurso ao TST => "
        "instancia='2g' (NUNCA 'stj').\n"
        "- Agravo de Petição = recurso na fase de execução. Identifique recorrente_polo pelo "
        "autor do recurso."
    ),
    "civel": (
        "CONTEXTO CÍVEL: o autor pode estar em qualquer posição — NÃO assuma lado. Apenas "
        "relate a natureza + quem recorreu (recorrente_polo) de forma neutra."
    ),
}


def _get(processo: Any, campo: str):
    """Lê de objeto (pydantic) OU dict."""
    if isinstance(processo, dict):
        return processo.get(campo)
    return getattr(processo, campo, None)


def _familia_key(processo: Any) -> str:
    """Família da mov — escolhe qual bloco de VOCAB_FAMILIA instrui o extrator.

    A família vem pronta do shared (`fetch_processo_context`), que lê a curadoria no
    banco. Este serviço não tem banco (`uses_cloud_sql: false`) e não classifica. Sem a
    família, o prompt não sai: um erro aqui é melhor que um card gravado com outra família.
    """
    familia = _get(processo, "familia")
    if familia not in VOCAB_FAMILIA:
        raise ValueError(f"payload sem familia: cnj={_get(processo, 'cnj')} familia={familia!r}")
    return familia


def _contexto_processo_block(processo: ProcessoContext) -> str:
    """Bloco NEUTRO do processo: classe + polos + matéria. SEM resolução do Tomador."""
    pa = _get(processo, "polo_ativo") or "(vazio)"
    pp = _get(processo, "polo_passivo") or "(vazio)"
    classe = _get(processo, "classe") or "(n/d)"
    materia = _get(processo, "materia") or "(n/d)"
    return (
        "=== CONTEXTO DO PROCESSO (da base — confie nestes dados) ===\n"
        f"Classe:  {classe}\n"
        f"Matéria: {materia}\n"
        f"Polo ATIVO:   {pa}\n"
        f"Polo PASSIVO: {pp}"
    )


# Regras de EXTRAÇÃO dos 6 fatos crus novos. NEUTRAS (relatar, não julgar). O mapeamento
# fato→sentido é código (derivacoes) — NÃO descrever favorável/desfavorável aqui.
_REGRAS_CRUS = """=== REGRAS DOS CAMPOS CRUS (relate, NÃO julgue) ===
- tem_decisao: true SÓ com decisão material. Expediente/intimação/juntada/penhora-online/
  vista/conclusão/processamento de recurso = false (e então natureza/recorrente/provido/
  resultado_interlocutorio = null). Penhora online NÃO é decisão de mérito.
- natureza/tem_decisao: classifique pelo ATO DESTE documento, NÃO pela decisão que ele
  menciona/transcreve. Dois casos críticos:
  · EMBARGOS DE DECLARAÇÃO (acolhidos OU rejeitados — inclusive "conhecidos e no mérito
    rejeitados"/"negado provimento aos embargos de declaração"): são recurso INTEGRATIVO,
    NÃO julgam o mérito da causa => natureza='interlocutoria'. O "mérito" aqui é o mérito
    DOS EMBARGOS (se há omissão/contradição), não o da ação — NÃO copie o "improcedente"/
    "procedente" da sentença/acórdão embargado pro card do EDcl. Só vira mérito se o texto
    diz "acolhidos COM EFEITOS INFRINGENTES" alterando o resultado.
  · DOCUMENTO MERAMENTE INFORMATIVO/CARTORÁRIO (certidão de inteiro teor, certidão de objeto
    e pé/narratória, relatório/extrato de andamento) que só REPORTA/TRANSCREVE atos já
    praticados: tem_decisao=false, natureza=null — não é o ato decisório (a decisão pertence
    ao ato original, que tem movimento próprio), MESMO que transcreva sentenças/acórdãos.
    Exceção: certidão que CERTIFICA trânsito em julgado explícito => transito_certificado=true
    (mas tem_decisao continua false).
- dispositivo: a PROVA das duas regras acima. Copie o TRECHO LITERAL que enuncia o desfecho
  (nunca parafraseie), até ~300 chars. Não achou a frase no texto => dispositivo=null E
  tem_decisao=false — é o mesmo teste dito de outro jeito: se você não consegue APONTAR onde
  o documento decide, ele não decide. ⛔ null é resposta correta; inventar não é.
- acao_julgada_cnj: o SUJEITO da decisão — de QUAL ação é este julgamento. null = a ação
  julgada é a DESTE processo, e é a resposta normal na esmagadora maioria dos documentos.
  Preencha SÓ quando o documento julga OUTRA ação E diz o número dela: copie o CNJ LITERAL
  que está escrito (ex.: "julgo improcedentes os embargos à execução fiscal nº X",
  "traslade-se a sentença para os autos da execução principal nº X"). O caso típico é
  sentença de EMBARGOS trasladada pros autos da EXECUÇÃO. ⛔ Não invente, não deduza e não
  repita o número deste processo — número que não está no texto => null.
- recorrente_polo + provido: SÓ em decisão de RECURSO. Leia no texto QUEM recorreu (apelante/
  agravante/recorrente), ache em qual polo ele está ('ativo'/'passivo'), e o resultado
  (provido/negado/parcial/não-conhecido). Se não der pra identificar o recorrente =>
  recorrente_polo=null. NÃO diga se foi bom/ruim pra alguém.
- recorrente_parte: com o provido, o NOME de quem recorreu COPIADO do ato ('A; B' quando são
  vários). null quando o ato não nomeia quem recorreu ("o recurso da executada") e quando
  algum recorrente fica sem nome: não escreva o papel e não tire o nome do contexto do processo.
- pedido_parte: com a natureza procedente ou improcedente, o NOME de quem fez o
  pedido que ESTE ato julga, COPIADO do ato: o autor, o embargante, o impetrante, o requerente ('A; B'
  quando são vários). Nos embargos à execução, é o embargante, e não o exequente. null quando o ato
  não nomeia quem pediu ("julgo improcedentes os embargos") e quando algum fica sem nome: não
  escreva o papel e não tire o nome do contexto do processo. null com qualquer outra natureza.
- instrumento_cautelar: marque 'suspensao_seguranca' SÓ se for o incidente da Lei 8.437/12.016
  (requerido pelo ENTE PÚBLICO à PRESIDÊNCIA do tribunal pra sustar liminar). Liminar/MS comum
  => null. Precisão aqui é crítica. NÃO marque instrumento_cautelar numa SENTENÇA FINAL
  (procedente/improcedente) — instrumento é de decisão incidental/interlocutória.
- resultado_interlocutorio + requerente_polo: SÓ para TUTELA/LIMINAR/medida cautelar SUBSTANTIVA.
  Diga se foi 'deferida'/'indeferida' E qual polo PEDIU (requerente_polo='ativo'/'passivo').
  ⚠ NÃO preencha para DESPACHO DE IMPULSO: 'deferir a inicial', 'determinar citação', 'deferir
  penhora/penhora online', 'conceder prazo' são ANDAMENTO PROCEDIMENTAL (não tutela) =>
  resultado_interlocutorio=null, requerente_polo=null.
- motivo_extincao: PREENCHA SÓ quando natureza='extinto_sem_merito'. Sentença de mérito
  (procedente/improcedente) => motivo_extincao=null. 'satisfacao' EXIGE texto explícito de
  PAGAMENTO/QUITAÇÃO/satisfação da obrigação (art. 924 II) — mero 'arquivamento'/'baixa'/
  'prejudicado' NÃO é satisfacao.
- efeito_suspensivo: true se o recurso/decisão suspende os efeitos da decisão recorrida.
- evento_garantia.tipo='acionamento' = ordem de EXECUTAR/converter a garantia em pagamento
  (intime-se a garantidora a pagar/depositar). Distinga de 'levantamento' (restituição da
  garantia AO depositante). ⛔ Intimar uma PARTE (executado, devedor) a pagar a dívida NÃO é
  acionamento: é o campo abaixo.
- evento_garantia na PEÇA DE PARTE (petição, recurso, embargos, contestação, contrarrazões, parecer):
  veja antes QUEM assina. Quem DÁ a garantia a oferece: ele a apresenta ('apresentacao'), a troca por
  outra ('substituicao') ou junta o endosso, o complemento ou a renovação dela ('reforco'). Quem a
  garantia PROTEGE (o credor, a Fazenda) não a oferece: a peça dele é sempre 'nenhum', ainda que concorde
  com a garantia ou peça que a outra parte a corrija, reforce ou troque. Todo o resto também é 'nenhum',
  como o pedido de prazo e o de levantamento: a parte PEDE, e o juízo decide. O pedido contra a garantia
  vai em `ataque_garantia_tipo`. Com o evento 'nenhum', o `subtipo` ainda diz de que garantia a peça trata.
- intimacao_pagamento_polo: o POLO ('ativo'/'passivo') da PARTE que o ato manda intimar para
  PAGAR ou DEPOSITAR a dívida em prazo ("intime-se a executada para pagar o débito em 15
  dias"). null quando o ato não manda pagar, quando só a garantidora é intimada (acionamento),
  quando a cobrança é só de custas, taxa ou honorários, na citação inicial para pagar ou
  garantir, e na peça de parte que só PEDE a intimação.
- intimacao_pagamento_parte: com o polo acima, o NOME dessa parte COPIADO do ato ('A; B' quando
  são várias). null quando o ato não nomeia a parte ("intime-se a executada") e quando alguma das
  partes intimadas fica sem nome: não escreva o papel e não tire o nome do contexto do processo.
- pagamento_declarado_polo: o POLO ('ativo'/'passivo') da PARTE cuja peça DECLARA a dívida PAGA,
  QUITADA ou LIQUIDADA, ou PEDE a extinção POR PAGAMENTO (art. 924, II). null no ato do juízo, na
  petição inicial, no pedido de prazo ou de PARCELAMENTO, no pagamento de parte do valor, no
  pagamento só de custas ou honorários, na peça sobre a GARANTIA e na palavra de modelo ("até a
  satisfação do crédito"). Na quitação de só 1 das CDAs, o trecho traz o número dela: sem ele, null.
- pagamento_declarado_trecho: com o polo acima, o TRECHO LITERAL que declara o pagamento, com o
  número da CDA quando a peça o traz. Sem o trecho, os 2 campos ficam null.
- ataque_garantia_tipo: o que a PARTE ou o Ministério Público PEDE ao juízo CONTRA a garantia. 'acionar' =
  que ela seja PAGA: que a garantidora (a seguradora, o fiador) pague, deposite ou honre a garantia, que o
  juízo reconheça o SINISTRO, ou que ele execute ou converta a garantia em pagamento. 'recusar' = o CREDOR
  que ela protege NÃO A ACEITA: ele a recusa, ou pede que o juízo não a aceite ou mande trocá-la por outra
  forma. Leia os PEDIDOS até o fim: o pedido sucessivo, subsidiário ou sob condição ("sob pena de
  sinistro") conta. Com os 2, 'acionar'. null nestes casos:
  · o ato do juízo;
  · a DEFESA do executado, da seguradora ou do fiador: quem impugna o acionamento, recorre dele ou pede
    para SUSTÁ-LO, ou diz que a apólice não cobre, não quer pagar. Isso não é 'acionar' nem 'recusar';
  · a peça que concorda com a garantia, a oferece ou só a menciona;
  · a peça que aponta defeito e pede só o AJUSTE ("intime-se a executada para sanar os vícios"): endosso,
    correção, complemento, renovação, documento;
  · a peça que só ARGUMENTA que há sinistro, cita a cláusula da apólice ou conta o pedido de outro;
  · o pedido de penhora ou de bloqueio de dinheiro, ainda que cite a garantia como condição.
- ataque_garantia_polo: com o tipo acima, o POLO ('ativo'/'passivo') de quem pede. Compare quem assina a
  peça com os nomes dos 2 polos: o Ministério Público e a Fazenda também podem ser a parte de um polo.
  null só quando quem pede não está em nenhum dos 2: o pedido vale sem o polo.
- ataque_garantia_trecho: com o tipo acima, o TRECHO LITERAL do PEDIDO contra a garantia (o que a peça quer
  que o juízo faça), e não o argumento nem a cláusula da apólice. Sem o trecho, os 3 campos ficam null.
- causa_suspensao: quando o ATO do juízo suspende a cobrança (a exigibilidade, a execução ou os efeitos de uma
  decisão), o MOTIVO que ele dá. Leia a fundamentação, e não só o dispositivo:
  · 'garantia_aceita': a dívida está garantida (seguro garantia, apólice, fiança, penhora, caução) e o ato não
    dá outro motivo concreto. Vale também quando ele suspende até o julgamento de outra ação por causa da
    garantia, e na liminar ou tutela que só aceita a apólice.
  · 'liminar': o ato diz QUAL argumento de mérito do devedor acha plausível. A frase de fórmula ("presentes os
    requisitos", "probabilidade do direito", "relevantes os fundamentos") não é argumento.
  · 'deposito' (dinheiro), 'parcelamento_transacao', 'irdr_tema_repetitivo', 'causa_prejudicial' (outra ação,
    sem a garantia como motivo).
  · A garantia E outro motivo concreto: o OUTRO motivo. "Garantido o juízo" sem o tipo da garantia: null.
  null na peça de PARTE, no ato que não suspende, no ato que não diz o motivo e no motivo fora dos 6.
- causa_suspensao_trecho: com a causa acima, o TRECHO LITERAL que diz por que o ato suspende. Sem o trecho, os 2
  campos ficam null.
- efeito_divida: só no ATO do juízo, o que ele faz com a DÍVIDA cobrada (débito, CDA, auto de infração,
  lançamento, multa, processo administrativo). 'cancela' = desfaz a dívida INTEIRA que cita, sem prazo (anula,
  cancela, extingue, declara nula, inexigível, prescrita ou decaída). 'suspende' = suspende a EXIGIBILIDADE da
  dívida (art. 151 do CTN) por um tempo, ou proíbe a credora de cobrá-la. 'nenhum' = o ato recebe os embargos ou o
  recurso com efeito suspensivo, ou suspende o processo ou a execução (isso para o processo, e não a dívida). E
  também quando ele desfaz só uma PARTE da dívida, só aceita a garantia, ou nega, revoga ou julga improcedente. E
  quando ele desfaz OUTRO ato ligado à dívida: a penhora, a citação, o protesto, o CADIN, o arrolamento, a exclusão
  do parcelamento, a decisão que manda julgar de novo. A inexigibilidade por causa da garantia ou do depósito é
  'suspende', e não 'cancela': ela dura enquanto eles duram.
- efeito_divida_trecho: com 'cancela' ou 'suspende', o TRECHO LITERAL que cancela ou suspende, com a dívida que
  ele cita e o número dela quando o ato o traz. Sem o trecho, os 2 campos ficam null."""


def _build_orfao_prompt_v4(
    processo: ProcessoContext,
    mov: MovInput,
    documentos_anexados: list[DocAnexado],
) -> str:
    """Prompt NEUTRO pro ramo DOCUMENTO (classe 1D) — doc analisado isoladamente, sem
    movimento vinculado ("avulso"; ex-"órfão").

    Saída = MovFactSheetCardV4 (mesmo schema). natureza de_fluxo/acessorio entra como
    RACIOCÍNIO (orienta data + se há decisão), não como campo. SEM fundação-do-Tomador.
    Leva VOCAB_FAMILIA + _REGRAS_CRUS (um doc pode ser uma sentença — precisa das mesmas
    regras de extração do ramo movimento) + metadata do doc (o título identifica a peça
    — ex: 'PETICAO INICIAL').
    """
    doc = documentos_anexados[0] if documentos_anexados else None
    txt = (doc.text_content or "").strip() if doc else ""
    if not txt:
        txt = (mov.texto or "").strip()

    meta_bits = []
    if doc:
        if doc.tipo:
            meta_bits.append(f"tipo: {doc.tipo}")
        if doc.titulo:
            meta_bits.append(f"titulo: {doc.titulo}")
        if doc.data_documento:
            meta_bits.append(f"data_documento: {doc.data_documento}")
        if doc.provider:
            meta_bits.append(f"fonte: {doc.provider}")
    meta_line = ("\n  " + " | ".join(meta_bits)) if meta_bits else ""

    fam = _familia_key(processo)

    return f"""Você é um extrator de FATOS NEUTROS de documentos judiciais brasileiros.
RELATE objetivamente o que o documento contém — NÃO julgue se algo é bom ou ruim para
alguém. A composição dos polos já vem pronta no CONTEXTO DO PROCESSO abaixo; identifique
em QUAL POLO ('ativo' ou 'passivo') está cada ator citado no texto. O julgamento é feito
por outro sistema.

Este é um DOCUMENTO AVULSO — analisado isoladamente, sem movimento processual vinculado.
Classifique-o e produza o FactSheet (mesmo schema dos demais).

RACIOCÍNIO sobre a NATUREZA do documento (orienta data e se há decisão):
- PEÇA DESTE PROCESSO ('de_fluxo'): tem ato/momento processual próprio nestes autos
  (petição, decisão, sentença, despacho, acórdão, certidão deste juízo). Tem data própria.
- ANEXO ('acessorio'): juntado como prova/instrução, SEM ato próprio nestes autos
  (contrato, apólice, procuração, nota fiscal, guia). Se o documento CLARAMENTE pertence a
  OUTRO órgão/rito (PROCON, INSS, Receita, junta comercial) — é 'acessorio', MESMO com forma
  de ato. Só é 'de_fluxo' o produzido DENTRO deste processo judicial.
- Para 'acessorio'/documento de fora: tem_decisao=false. Para 'de_fluxo' que SEJA peça
  decisória (sentença/decisão/acórdão deste processo): tem_decisao pode ser true + os fatos
  neutros (natureza/recorrente_polo/provido…) que o texto sustentar.

{_contexto_processo_block(processo)}

{VOCAB_FAMILIA[fam]}

{TAXONOMIA_TIPO_DOC}

{_REGRAS_CRUS}

=== DOCUMENTO (id {mov.mov_id}) ==={meta_line}
{_render_doc_body(doc, txt, _V4_DOC_TEXT_CAP)}

Extraia os fatos neutros no schema MovFactSheetCardV4. Preencha SÓ o que o texto sustenta;
o resto null."""


# Guarda de janela do ramo petição (peticao_extract): petições reais têm 100k+ chars
# e os conectores (CDA em planilha, citações) podem estar em qualquer ponto — cap alto
# alinhado à decisão "sem limite primeiro, qualidade > custo", limitado só pela janela
# do flash-lite (1M tokens ≈ 4M chars; 200k chars ≈ 50k tokens).
_PETICAO_TEXT_CAP_CHARS = 200_000

# ⭐ STEERING DOS ANEXOS (v1.5) — o fix RAIZ do AIIM-miss, provado por repro.
#
# Sem este parágrafo o prompt não diz que há PDFs anexados à chamada: ele apresenta o
# texto concatenado como sendo A peça inteira e fecha com "Preencha SÓ o que o TEXTO
# sustenta". Com isso o modelo ANCORA no texto e trata os PDFs como redundância — não é
# cegueira: na repro offline (mesmos bytes, mesmo endpoint Vertex, temp 0) a chamada sem
# o parágrafo reproduz o miss DETERMINISTICAMENTE, e a MESMA carga com ele extrai o par
# PA+AIIM completo (com `par_numero` cruzado e âncora que o guard do sink aceita). O caso
# típico é a inicial em VETOR, com o AIIM só dentro do PDF.
#
# ⛔ CONDICIONAL POR CONSTRUÇÃO: só entra quando o gate REALMENTE mandou ≥1 PDF (o caller
# passa `pdfs_anexados=True` no ramo Vision). Sem anexo o prompt fica sem o parágrafo — e
# o caminho texto é o grosso do volume.
_STEER_PDF_ANEXADOS = (
    "ATENÇÃO — DOCUMENTOS PDF ANEXADOS A ESTA CHAMADA: além do texto acima, estão"
    " anexados PDFs que são PARTES {da_peca} cujo texto NÃO pôde ser extraído (páginas em"
    " imagem/vetor). O texto acima NÃO os contém. LEIA os PDFs anexados página a página:"
    " as CDAs, os processos citados e os processos administrativos (inclusive pares"
    " 'Processo Administrativo nº X (AIIM nº Y)') podem estar SOMENTE neles. Texto e PDFs"
    " são complementares, não redundantes."
)


def _steer_block(pdfs_anexados: bool, da_peca: str) -> str:
    """O bloco de steering, ou string VAZIA. Vazio ⇒ prompt byte-idêntico ao sem-anexo."""
    if not pdfs_anexados:
        return ""
    return "\n\n" + _STEER_PDF_ANEXADOS.format(da_peca=da_peca)


def _build_peticao_prompt_v4(
    processo: ProcessoContext,
    mov: MovInput,
    documentos_anexados: list[DocAnexado],
    pdfs_anexados: bool = False,
) -> str:
    """Prompt do ramo PETIÇÃO INICIAL (peticao_extract) — FASE 4 conexos.

    Diferenças vs o ramo DOCUMENTO: contexto AFIRMATIVO (a integração já identificou
    que ESTE doc é a petição inicial — `fetch_peticao_doc` do shared) + extração
    DIRIGIDA dos conectores (cdas + processos_citados com papel). Escopo = SÓ petição
    inicial: fora dela a precisão das citações despenca.

    As regras jurídicas de `papel` são DS do Alfredo; mudança nelas pede mini-eval de
    petições rotuladas.
    """
    doc = documentos_anexados[0] if documentos_anexados else None
    txt = (doc.text_content or "").strip() if doc else ""
    if not txt:
        txt = (mov.texto or "").strip()

    meta_bits = []
    if doc:
        if doc.titulo:
            meta_bits.append(f"titulo: {doc.titulo}")
        if doc.data_documento:
            meta_bits.append(f"data_documento: {doc.data_documento}")
        if doc.provider:
            meta_bits.append(f"fonte: {doc.provider}")
    meta_line = ("\n  " + " | ".join(meta_bits)) if meta_bits else ""

    fam = _familia_key(processo)

    return f"""Você é um extrator de FATOS NEUTROS de peças judiciais brasileiras.
RELATE objetivamente — NÃO julgue se algo é bom ou ruim para alguém. A composição dos
polos já vem pronta no CONTEXTO DO PROCESSO abaixo. O julgamento é feito por outro sistema.

Este documento É a PETIÇÃO INICIAL deste processo (já identificada pela integração —
confie nisso). Sua missão tem DUAS partes:

PARTE 1 — FactSheet da peça (campos do card):
- tipo_doc='peticao_inicial'. tem_decisao=false e decisao toda null (petição é pedido da
  parte, não decisão judicial).
- intimacao_pagamento_polo=null e intimacao_pagamento_parte=null: a petição PEDE a intimação,
  e o pedido não é o ato.
- resumo_ato: a TESE e o PEDIDO da inicial em até ~150 palavras (quem pede, o quê, com
  que fundamento principal).
- evento_garantia: SÓ se a petição OFERECE garantia (seguro garantia/fiança/depósito) —
  tipo='apresentacao' + subtipo. Senão 'nenhum'.
- valores: valor_debito_executado/valor_garantia quando explícitos.
- valor_causa_declarado: o VALOR DA CAUSA que a própria petição DECLARA ('Dá-se à causa o
  valor de R$ X', 'Valor da causa: R$ X'). Se uma EMENDA o retifica, use o da EMENDA. É o
  valor atribuído à CAUSA — NÃO o débito executado, NÃO a garantia, NÃO o valor de uma CDA.
  Quando preencher, copie em `valor_causa_evidencia` o trecho LITERAL (~120 chars) onde o
  valor é declarado, com o número como está escrito — valor sem esse trecho é DESCARTADO
  pela integração. Se a peça não declara, os dois null.
- debito_ou_credito: existe DÉBITO A GARANTIR nesta ação? Copie em `debito_ou_credito_evidencia`
  o trecho LITERAL (~200 chars) do PEDIDO que sustenta a resposta — resposta sem esse trecho é
  DESCARTADA pela integração.
  · 'debito' — o fisco ou o credor COBRA, ou pode cobrar, da parte privada um valor ainda NÃO
    PAGO, e esta ação o discute ou o garante. Ex.: execução fiscal, embargos, anulatória de
    débito, lançamento ou auto de infração, mandado de segurança ou tutela contra cobrança ou
    exigência, garantia oferecida antes da execução, compensação NÃO homologada (os débitos
    compensados voltam a ser cobrados). Vale também quando a ação pede um crédito E se defende
    de uma cobrança assim (pedido misto).
  · 'credito' — a ação PEDE dinheiro de volta para a parte privada (restituição, repetição de
    indébito, ressarcimento, anulatória da decisão que NEGOU restituição ou ressarcimento), e
    nada lhe é cobrado. ⚠️ Débito JÁ EXTINTO (pago, ou compensado com a compensação homologada)
    que a ação pede para cancelar ou revisar, só para liberar o crédito, NÃO é cobrança.
  · 'incerto' — a peça não deixa dizer.
  ⚠️ 'crédito tributário' é o crédito do FISCO, ou seja, o DÉBITO da parte privada. Responda
  pelo PEDIDO da inicial, nunca pelo resultado provável.
- objeto_da_acao: a MATÉRIA desta ação é FISCAL? Copie em `objeto_da_acao_evidencia` o trecho
  LITERAL (~200 chars) do PEDIDO ou da causa de pedir que sustenta a resposta — a integração
  audita a resposta por esse trecho.
  · 'fiscal' — a ação discute TRIBUTO ou ato do FISCO: imposto, taxa ou contribuição (inclusive
    a previdenciária), o lançamento, o auto de infração e a multa do fisco (inclusive a isolada
    e a aduaneira), a dívida ativa e a CDA, a compensação, a restituição ou o ressarcimento de
    tributo, o processo administrativo na Receita Federal, no CARF, na PGFN, na SEFAZ, no TIT ou
    na Fazenda municipal, a certidão de regularidade fiscal, o despacho aduaneiro.
  · 'outro' — a ação discute OUTRA matéria: indenização, contrato, licitação, concessão, imóvel
    público (foro, laudêmio, taxa de ocupação), a multa ou a sanção de órgão que NÃO é o fisco
    (IBAMA, agência reguladora, ANM, TCU, CADE, Procon), meio ambiente, consumidor, trabalho.
    ⚠️ O processo administrativo ou o processo de origem que a peça CITA não torna a ação
    fiscal: o processo da licitação, da agência ou do IBAMA e a ação civil pública de origem
    são de outra matéria.
  · 'incerto' — a peça não deixa dizer. Na dúvida, 'incerto'.
  Responda pelo PEDIDO e pela causa de pedir DESTA ação, nunca pelo processo que ela cita.

PARTE 2 — EXTRAÇÃO DIRIGIDA dos CONECTORES (o motivo deste passe):
- cdas[]: TODOS os números de CDA/inscrição em dívida ativa que ESTE processo executa ou
  discute (corpo da petição E planilhas/listas anexas ao texto), ESCRITOS no documento.
  Número LITERAL como está no texto + ente/tributo/valor quando explícitos. NÃO normalize
  o número. Artigo de lei NÃO é CDA.
- processos_citados[]: SÓ números de PROCESSO JUDICIAL no formato CNJ
  (NNNNNNN-DD.AAAA.J.TR.OOOO, ou 20 dígitos contínuos) que estejam ESCRITOS no
  documento. NÃO são processos: artigos de lei (CF/CPC/CTN), números de lei ou LC
  (ex: Lei 12.016, LC 190/22), súmulas, e registros de tribunal superior fora do
  formato CNJ (RE/AREsp/ADI + número curto). NUNCA extraia números mencionados
  NESTAS INSTRUÇÕES — só o que está no documento. Campo crítico `papel`:
  · 'originario' — o contexto indica o processo de ORIGEM desta ação: 'distribuição por
    dependência', 'Processo de Origem', 'processo originário', 'nos autos da Execução
    Fiscal nº', 'em apenso a'. É o sinal de ouro — só marque com GATILHO TEXTUAL claro.
    Processo PARADIGMA / prova emprestada / caso de outro autor citado como exemplo NÃO
    é originário (mesmo que envolva a mesma empresa) => 'jurisprudencia' ou 'incerto'.
  · 'jurisprudencia' — CNJ dentro de ementa/precedente citado (assinaturas: 'Rel. Des.',
    'Relator:', 'Data de Julgamento', Turma/Câmara, sufixo de 2ª instância).
  · 'derivado'/'incidente' — outra ação derivada/incidental LIGADA A ESTE processo,
    envolvendo a MESMA empresa/parte privada (a parte pública pode variar: Fazenda,
    autoridade coatora, ente). Se o contexto mostra caso de OUTRA empresa/parte citado
    como exemplo ou precedente, NÃO é derivado => 'jurisprudencia' (se em ementa) ou
    'incerto'.
  · 'incerto' — não dá pra classificar com segurança (a integração decide depois com
    dados que você não tem — na dúvida, prefira 'incerto' a chutar papel relacional).
  Em TODOS: copie ~120 chars de contexto ao redor da citação (campo `contexto`).
  NÃO converta números incompletos pra 20 dígitos: se o número no documento não está
  no formato CNJ completo (RE/AREsp/ADI/registros curtos), NÃO o estique — ignore.
- processos_administrativos_citados[]: números de PROCESSO ADMINISTRATIVO citados na petição,
  ESCRITOS no documento, com o número LITERAL.
  ⚠️ PAR "Processo Administrativo nº X (AIIM nº Y)": emita os DOIS como itens SEPARADOS —
  um com o número do PA, outro com o número do AIIM (tipo='tit_sp') — e em CADA um preencha
  `par_numero` com o número LITERAL do outro. Nunca descarte o número do parêntese. Se o
  número aparece sozinho, par_numero=null.
  `tipo` — 'pa' é o DEFAULT; os outros quatro são AFIRMAÇÕES sobre a ESFERA e só valem com
  sinal no texto:
  · 'pa' — processo administrativo cuja esfera o documento NÃO deixa clara. É o DEFAULT:
    na dúvida sobre o órgão, use 'pa'. ⛔ NÃO afirme federal só porque o número "parece" um
    NUP: PA estadual também usa número comprido com barra e ano.
  · 'paf' — fiscal FEDERAL, AFIRMADO por um dos dois sinais: (i) o texto nomeia órgão
    federal (Receita Federal / RFB / CARF / DRJ / Delegacia da Receita / PGFN), ou (ii) o
    número está na máscara NUP federal NNNNN.NNNNNN/AAAA-DD (5+6 dígitos antes da barra).
    Do número NÃO dá pra afirmar CARF.
  · 'tit_sp' — o AIIM / auto de infração e imposição de multa de SÃO PAULO (N.NNN.NNN-D),
    e SÓ quando o texto NOMEIA São Paulo: Tribunal de Impostos e Taxas, SEFAZ-SP, DRT,
    Secretaria da Fazenda do Estado de São Paulo. ⛔ Auto de infração ESTADUAL cujo estado
    o texto não nomeia como São Paulo NÃO é 'tit_sp' — mesmo com o número na máscara
    N.NNN.NNN-D. Nesse caso use 'pa_estadual' (se o texto nomeia o órgão estadual) ou 'pa'.
  · 'pa_estadual' — processo administrativo de fisco ESTADUAL: o texto nomeia o órgão
    (Secretaria da Fazenda de um estado, SEFAZ, verificação fiscal estadual, defesa/recurso
    administrativo estadual). É o PROCESSO, não o auto — se o número que você está extraindo
    é o do AIIM PAULISTA, ele é 'tit_sp'.
  · 'pa_municipal' — processo ou auto de infração do fisco MUNICIPAL: o texto nomeia a
    Prefeitura, a Secretaria ou a Fazenda do Município, ou o auto é o AII (Auto de Infração e
    Intimação). ⛔ O auto da PREFEITURA nunca é 'tit_sp', mesmo com "São Paulo" nomeado e o
    número na máscara N.NNN.NNN-D: São Paulo é também o nome da cidade, e o AII tem a mesma
    máscara do AIIM estadual. Use 'pa_municipal' só quando o órgão municipal lavrou o auto ou
    conduz o processo: a Prefeitura citada de passagem (o alvará, o IPTU, o endereço) não
    basta, e a cidade sozinha ("Município de São Paulo") também não. ⛔ Se o trecho nomeia
    também o fisco estadual (SEFAZ, TIT, Secretaria da Fazenda do Estado), não use
    'pa_municipal'.
  NÃO é PA o número que identifica outra coisa: a CDA (=> cdas[]), a ação JUDICIAL
  (=> processos_citados[]), a lei, o benefício do INSS e o ACÓRDÃO ('Acórdão nº NNNN-NNN.NNN'
  é a DECISÃO: se a citação traz também o 'Processo nº ...', extraia só esse). Só o que ESTÁ
  escrito no documento.
  Em TODOS: copie ~120 chars de contexto ao redor da citação (campo `contexto`).
  `uf` — a sigla do ESTADO do órgão que instaurou/lavrou o processo, e SÓ quando o texto
  NOMEIA o estado ou o órgão estadual ('SEF/MG', 'SEFAZ-SP', 'Secretaria de Estado de
  Fazenda de Minas Gerais'). No 'pa_municipal', é o estado do município, quando o texto o
  nomeia ('Prefeitura do Município de São Paulo' -> 'SP'). Quando preencher `uf`, copie em
  `uf_evidencia` o trecho
  (~120 chars) onde o estado é NOMEADO — uf sem esse trecho é DESCARTADA pela integração.
  ⛔ NUNCA derive a `uf` do tribunal onde o processo JUDICIAL tramita, nem do `tipo` que
  você escolheu: onde o auto está sendo discutido não diz de que fisco ele É. Na dúvida,
  uf=null e uf_evidencia=null — que é o caso normal.
  `papel` — o PAPEL deste processo administrativo NESTA ação, pelo CONTEXTO da citação:
  · 'discutido' — o PA que ESTA ação discute ou de que depende: o auto de infração/
    lançamento impugnado, a compensação/PER-DCOMP não homologada, o pedido de restituição/
    ressarcimento/habilitação de crédito, o processo administrativo de cobrança da CDA
    executada. Vale também quando a petição cita o acórdão do CARF/TIT proferido NESSE PA.
  · 'precedente' — PA citado como JURISPRUDÊNCIA: a decisão de OUTRO processo
    administrativo, trazida pra sustentar a tese. SÓ com ASSINATURA de jurisprudência na
    própria citação: 'Acórdão nº', Relator(a)/Conselheiro(a), ementa, Turma/Câmara, sessão
    de julgamento. Em geral é de OUTRO contribuinte; outro processo da própria parte citado
    só pela decisão também é 'precedente'.
  · 'incerto' — o texto não deixa dizer. PA sem ligação explícita com ESTA ação E sem
    assinatura de jurisprudência é 'incerto' — nunca 'precedente' por falta de sinal. Mesmo
    tributo ou mesma tese, sozinhos, não decidem o papel.
- NÃO deduza direção do par (quem é mais novo/velho) — a integração resolve por data.
- confianca_extracao: 0-1 sobre a EXTRAÇÃO dos conectores (texto limpo=alta; OCR
  ruidoso/citações ambíguas=baixa).

{_contexto_processo_block(processo)}

{VOCAB_FAMILIA[fam]}

=== PETIÇÃO INICIAL (id {mov.mov_id}) ==={meta_line}
{txt[:_PETICAO_TEXT_CAP_CHARS]}{_steer_block(pdfs_anexados, "DA PETIÇÃO INICIAL")}

Extraia no schema PeticaoExtractCardV4. Preencha SÓ o que o texto sustenta; o resto null."""


def _build_doc_incerto_prompt_v4(
    processo: ProcessoContext,
    mov: MovInput,
    documentos_anexados: list[DocAnexado],
    pdfs_anexados: bool = False,
) -> str:
    """Prompt do ramo 1X (doc_incerto_extract) — doc de tipo NÃO identificado.

    Variante do 1P pro fallback do identify (camada L3 — doc substancial do 1º
    dia da captura, sem confirmação de tipo): frame de INCERTEZA + classificação
    ativa via TAXONOMIA completa (do ramo 1D) + a MESMA extração relacional do
    1P com papel MAIS conservador (default jurisprudência/incerto em peça
    decisória — decisões citam precedente o tempo todo). A regra crua do 1º dia
    não acerta o identify; aqui a incerteza vai pra prompt e a extração degrada com
    graça. Schema REUSA PeticaoExtractCardV4 (já tem tipo_doc). Decisão do Elton.
    """
    doc = documentos_anexados[0] if documentos_anexados else None
    txt = (doc.text_content or "").strip() if doc else ""
    if not txt:
        txt = (mov.texto or "").strip()

    meta_bits = []
    if doc:
        if doc.tipo:
            meta_bits.append(f"tipo: {doc.tipo}")
        if doc.titulo:
            meta_bits.append(f"titulo: {doc.titulo}")
        if doc.data_documento:
            meta_bits.append(f"data_documento: {doc.data_documento}")
        if doc.provider:
            meta_bits.append(f"fonte: {doc.provider}")
    meta_line = ("\n  " + " | ".join(meta_bits)) if meta_bits else ""

    fam = _familia_key(processo)

    return f"""Você é um extrator de FATOS NEUTROS de documentos judiciais brasileiros.
RELATE objetivamente — NÃO julgue se algo é bom ou ruim para alguém. A composição dos
polos já vem pronta no CONTEXTO DO PROCESSO abaixo. O julgamento é feito por outro sistema.

A integração NÃO conseguiu identificar o TIPO deste documento. Ele foi selecionado por
ser um documento substancial do primeiro dia disponível da captura — PODE ser a petição
inicial, mas pode ser decisão, sentença, despacho, certidão, manifestação ou um anexo.
NÃO assuma que é a petição inicial. Sua missão tem DUAS partes:

PARTE 1 — CLASSIFICAR e produzir o FactSheet:
- tipo_doc: classifique pelo CONTEÚDO usando a TAXONOMIA COMPLETA abaixo (a mesma dos
  demais ramos — não há lista resumida aqui). Atenção à distinção mais traiçoeira deste
  ramo: 'peticao_inicial' (inaugura a ação) × 'peticao' (manifestação intercorrente) —
  só marque inicial com os 4 sinais: endereçamento ao juízo + qualificação das partes +
  causa de pedir + pedidos.
- RACIOCÍNIO sobre a NATUREZA (orienta data e se há decisão):
  · PEÇA DESTE PROCESSO ('de_fluxo'): tem ato/momento processual próprio nestes autos.
  · ANEXO ('acessorio'): juntado como prova/instrução, sem ato próprio nestes autos. Se
    pertence a OUTRO órgão/rito (PROCON, INSS, Receita) é 'acessorio' mesmo com forma de ato.
- Petição (inicial ou não) e 'acessorio': tem_decisao=false e decisao toda null. Peça
  decisória DESTE processo (sentença/decisão/acórdão): tem_decisao pode ser true + os
  fatos neutros que o texto sustentar (mesmas regras de extração do ramo movimento).
- resumo_ato: o que o documento É e o que contém, em até ~150 palavras.
- evento_garantia: SÓ se o documento OFERECE/JUNTA garantia (seguro garantia/fiança/
  depósito) — tipo + subtipo. Senão 'nenhum'.
- valores: valor_debito_executado/valor_garantia quando explícitos.
- valor_causa_declarado: SÓ se o documento for a PETIÇÃO INICIAL (ou a emenda dela) e
  DECLARAR o valor da causa ('Dá-se à causa o valor de R$ X'); havendo emenda, o da EMENDA.
  Em QUALQUER outro tipo, null — sentença e decisão CITAM o valor da causa, não o declaram.
  Quando preencher, copie em `valor_causa_evidencia` o trecho LITERAL (~120 chars), com o
  número como está escrito — sem ele o valor é DESCARTADO pela integração.
- debito_ou_credito: SÓ se o documento for a PETIÇÃO INICIAL (ou a emenda dela). Em QUALQUER
  outro tipo, null, e `debito_ou_credito_evidencia` null. Na inicial: existe DÉBITO A GARANTIR?
  'debito' = o fisco ou o credor COBRA, ou pode cobrar, da parte privada um valor ainda NÃO PAGO,
  e esta ação o discute ou o garante (execução fiscal, embargos, anulatória de débito ou
  lançamento, mandado de segurança contra cobrança, compensação NÃO homologada), inclusive no
  pedido misto, que também pede um crédito; 'credito' = a ação PEDE dinheiro de volta para a
  parte privada (restituição, repetição de indébito, ressarcimento, anulatória da decisão que
  NEGOU restituição), e nada lhe é cobrado — débito JÁ EXTINTO (pago, ou compensado com a
  compensação homologada) que ela pede para cancelar, só para liberar o crédito, não é
  cobrança; 'incerto' = a peça não
  deixa dizer. ⚠️ 'crédito tributário' é o DÉBITO da parte privada. Copie em
  `debito_ou_credito_evidencia` o trecho LITERAL (~200 chars) do PEDIDO — sem ele a resposta é
  DESCARTADA pela integração.
- objeto_da_acao: SÓ se o documento for a PETIÇÃO INICIAL (ou a emenda dela). Em QUALQUER outro
  tipo, null, e `objeto_da_acao_evidencia` null. Na inicial: a MATÉRIA desta ação é FISCAL?
  'fiscal' = a ação discute TRIBUTO ou ato do FISCO (imposto, taxa ou contribuição, o lançamento,
  o auto de infração e a multa do fisco, a dívida ativa e a CDA, a compensação ou a restituição de
  tributo, o processo na Receita, no CARF, na PGFN, na SEFAZ, no TIT ou na Fazenda municipal, a
  certidão de regularidade fiscal, o despacho aduaneiro); 'outro' = a ação discute OUTRA matéria
  (indenização, contrato, licitação, concessão, imóvel público, a multa ou a sanção de órgão que
  NÃO é o fisco, como IBAMA, agência reguladora, ANM, TCU, CADE e Procon, meio ambiente,
  consumidor, trabalho) — o processo administrativo ou de origem que a peça CITA não torna a ação
  fiscal; 'incerto' = a peça não deixa dizer, e na dúvida 'incerto'. Copie em
  `objeto_da_acao_evidencia` o trecho LITERAL (~200 chars) do PEDIDO ou da causa de pedir — a
  integração audita a resposta por ele.

PARTE 2 — EXTRAÇÃO DIRIGIDA dos CONECTORES (independe do tipo classificado):
- cdas[]: TODOS os números de CDA/inscrição em dívida ativa que ESTE processo executa ou
  discute (corpo E planilhas/listas), ESCRITOS no documento. Número LITERAL + ente/
  tributo/valor quando explícitos. NÃO normalize. Artigo de lei NÃO é CDA.
- processos_citados[]: SÓ números de PROCESSO JUDICIAL no formato CNJ
  (NNNNNNN-DD.AAAA.J.TR.OOOO, ou 20 dígitos contínuos) ESCRITOS no documento. NÃO são
  processos: artigos de lei, números de lei/LC, súmulas, registros fora do formato CNJ
  (RE/AREsp/ADI + número curto). NUNCA extraia números mencionados NESTAS INSTRUÇÕES.
  Campo crítico `papel` — ATENÇÃO REDOBRADA aqui: como o tipo do documento é incerto,
  citações têm probabilidade MAIOR de ser jurisprudência/referência (decisões e
  sentenças citam precedentes o tempo todo):
  · 'originario' — SÓ com gatilho textual explícito: 'distribuição por dependência',
    'Processo de Origem', 'processo originário', 'nos autos da Execução Fiscal nº',
    'em apenso a'. Paradigma/prova emprestada/caso de outro autor NÃO é originário.
  · 'jurisprudencia' — CNJ dentro de ementa/precedente ('Rel. Des.', 'Relator:',
    'Data de Julgamento', Turma/Câmara). Em peça DECISÓRIA, o default de uma citação
    sem gatilho claro é jurisprudência ou 'incerto' — nunca 'derivado'.
  · 'derivado'/'incidente' — outra ação LIGADA A ESTE processo, da MESMA empresa/parte
    privada (a parte pública pode variar). Exige contexto explícito de ligação.
  · 'incerto' — na dúvida, SEMPRE prefira 'incerto' a chutar papel relacional.
  Em TODOS: copie ~120 chars de contexto ao redor da citação (campo `contexto`).
  NÃO converta números incompletos pra 20 dígitos — se não está no formato CNJ
  completo, ignore.
- processos_administrativos_citados[]: PROCESSO ADMINISTRATIVO citado, ESCRITO no doc,
  número LITERAL. `tipo` — 'pa' é o DEFAULT e os outros são AFIRMAÇÕES de esfera:
  'pa'=esfera que o documento NÃO deixa clara (na dúvida é este; ⛔ não afirme federal só
  porque o número parece NUP); 'paf'=fiscal FEDERAL afirmado — o texto nomeia órgão federal
  (Receita Federal/RFB, CARF, DRJ, PGFN) OU o número está na máscara NUP NNNNN.NNNNNN/AAAA-DD;
  'tit_sp'=AIIM/auto de infração de SÃO PAULO (N.NNN.NNN-D) — SÓ quando o texto NOMEIA São
  Paulo (Tribunal de Impostos e Taxas, SEFAZ-SP, DRT, Secretaria da Fazenda do Estado de São
  Paulo); ⛔ auto estadual de outro estado, ou sem o estado nomeado, NÃO é 'tit_sp' mesmo na
  máscara — use 'pa_estadual' ou 'pa'; 'pa_estadual'=processo administrativo
  de fisco ESTADUAL quando o texto NOMEIA o órgão (Secretaria da Fazenda estadual/SEFAZ,
  verificação fiscal) — é o PROCESSO, não o auto; 'pa_municipal'=processo ou auto de
  infração do fisco MUNICIPAL (o texto nomeia a Prefeitura, a Secretaria ou a Fazenda do
  Município, ou o auto é o AII) — ⛔ o auto da PREFEITURA nunca é 'tit_sp', mesmo com "São
  Paulo" nomeado e o número na máscara N.NNN.NNN-D; 'pa_municipal' só quando o órgão
  municipal lavrou o auto ou conduz o processo (a Prefeitura citada de passagem, como no
  alvará, ou a cidade sozinha não bastam), e nunca com o fisco estadual nomeado no mesmo trecho.
  ⚠️ PAR "Processo Administrativo nº X (AIIM nº Y)": emita os DOIS como itens SEPARADOS,
  cada um com `par_numero` = o número LITERAL do outro. Nunca descarte o do parêntese.
  Em TODOS: copie ~120 chars de contexto ao redor da citação (campo `contexto`).
  `uf` — sigla do ESTADO do órgão que instaurou/lavrou, SÓ quando o texto NOMEIA o estado ou
  o órgão estadual ('SEF/MG', 'SEFAZ-SP'), e no 'pa_municipal' o estado do município quando o
  texto o nomeia ('Prefeitura do Município de São Paulo' -> 'SP'); copie em `uf_evidencia` o trecho (~120 chars) que
  o nomeia — uf sem esse trecho é DESCARTADA. ⛔ NUNCA derive a uf do tribunal onde o
  processo JUDICIAL tramita nem do `tipo` escolhido. Na dúvida, uf=null.
  `papel` — o PAPEL do PA NESTE processo, pelo contexto: 'discutido'=o PA que este processo
  discute ou de que depende (auto de infração/lançamento impugnado, compensação/PER-DCOMP,
  pedido de crédito, cobrança da CDA executada — inclusive o acórdão proferido NESSE PA);
  'precedente'=PA citado como JURISPRUDÊNCIA, a decisão de OUTRO processo trazida pra
  sustentar a tese, em geral de outro contribuinte — e SÓ com ASSINATURA de jurisprudência
  na própria citação ('Acórdão nº', Relator(a)/Conselheiro(a), ementa, Turma/Câmara, sessão
  de julgamento); 'incerto'=na dúvida.
  ATENÇÃO REDOBRADA em peça DECISÓRIA (sentença e decisão citam PA o tempo todo): PA citado
  sem ligação explícita com ESTE processo e SEM assinatura de jurisprudência é 'incerto' —
  nunca 'precedente' por falta de sinal, e nunca 'discutido' sem a ligação.
  NÃO é admin o número de outra coisa: CDA (=> cdas[]), CNJ (=> processos_citados[]), lei,
  benefício do INSS, ACÓRDÃO ('Acórdão nº NNNN-NNN.NNN' é a DECISÃO — se a citação traz o
  'Processo nº', extraia só esse).
- NÃO deduza direção do par — a integração resolve por data.
- confianca_extracao: 0-1 sobre a EXTRAÇÃO dos conectores. Documento de tipo incerto
  ou OCR ruidoso => comece de 0.7 pra baixo.

{_contexto_processo_block(processo)}

{VOCAB_FAMILIA[fam]}

{TAXONOMIA_TIPO_DOC}

{_REGRAS_CRUS}

=== DOCUMENTO DE TIPO NÃO IDENTIFICADO (id {mov.mov_id}) ==={meta_line}
{_render_doc_body(doc, txt, _PETICAO_TEXT_CAP_CHARS)}{_steer_block(pdfs_anexados, "DESTE DOCUMENTO")}

Extraia no schema PeticaoExtractCardV4. Preencha SÓ o que o texto sustenta; o resto null."""


def build_mov_factsheet_prompt_v4(
    processo: ProcessoContext,
    mov: MovInput,
    documentos_anexados: list[DocAnexado] | None = None,
    classe: str | None = None,
    pdfs_anexados: bool = False,
) -> str:
    """Prompt v4 (fatos neutros) pra extrair o FactSheet de UMA movimentação.

    classe '1D' = ramo DOCUMENTO (doc avulso); classe 'peticao' = ramo PETIÇÃO
    INICIAL (peticao_extract, opt-in do caller: o materializer de petição do shared).

    `pdfs_anexados=True` acrescenta o STEERING dos anexos (v1.5) — só os ramos petição/
    doc_incerto o usam, e só quando o gate de Vision de fato mandou PDF. Os demais ramos
    ignoram: o caminho do mov manda 1 doc por entry, então o texto do prompt JÁ é o do
    documento cujo PDF foi anexado — não existe a discrepância que o steering corrige.
    """
    documentos_anexados = documentos_anexados or []

    if classe == "peticao":
        return _build_peticao_prompt_v4(processo, mov, documentos_anexados, pdfs_anexados)

    if classe == "doc_incerto":
        return _build_doc_incerto_prompt_v4(
            processo, mov, documentos_anexados, pdfs_anexados)

    if classe == "1D":
        return _build_orfao_prompt_v4(processo, mov, documentos_anexados)

    fam = _familia_key(processo)

    # Docs anexados (v4.4 sem-limite): TODOS os docs, sob orçamento agregado por
    # unidade. O doc que estoura o restante é truncado; excedentes viram marcador
    # explícito (no silent caps).
    has_docs = len(documentos_anexados) > 0
    if has_docs:
        blocks: list[str] = []
        remaining = _V4_DOCS_BUDGET
        rendered = 0
        total = len(documentos_anexados)
        for i, d in enumerate(documentos_anexados):
            if remaining <= 0:
                break
            # Perfil de leitura: evidência tabular → head+tail; peça → completo.
            raw = (d.text_content or "").strip()
            eff_text = (
                _evidencia_head_tail(raw)
                if _doc_reading_profile(d) == "evidencia" else raw
            )
            cap = min(_V4_DOC_TEXT_CAP, remaining)
            block = _summarize_doc(d, i, total, text_cap=cap, text_override=eff_text)
            remaining -= min(len(eff_text), cap)
            blocks.append(block)
            rendered += 1
        docs_block = "\n\n".join(blocks)
        if rendered < total:
            docs_block += (
                f"\n\n[+ {total - rendered} docs omitidos — orçamento de janela do modelo]"
            )
        docs_section = (
            f"\n\n=== DOCUMENTOS ANEXADOS A ESTA MOV ({total} doc(s)) ===\n{docs_block}"
        )
    else:
        docs_section = ""

    # Sem RESUMO DO PROCESSO no caminho v4 (decisão do prompt-review): a dependência
    # (resumo_ia) não é garantida em todo processo, e o bloco era contexto de FUNDO,
    # não desta mov. Se a qualidade dos 1A degradar, re-adicionar é a melhoria.

    # Instruções de uso do contexto — neutras (docs prevalecem; não copie).
    instrucoes = []
    if has_docs:
        instrucoes.append(
            "- A informação SUBSTANTIVA está nos DOCUMENTOS ANEXADOS — use o conteúdo deles "
            "pra preencher decisao/valores/evento_garantia.\n"
            "- resumo_ato sintetiza O QUE ESTÁ NESTA MOV (incl. os docs), NÃO copia o resumo do "
            "processo."
        )
    else:
        # ⛔ Sem teste ESTÉTICO aqui ("Snippet genérico (ex: 'Expedição de outros
        # documentos', 'Juntada de petição') => tem_decisao=false"): pedir ao modelo um
        # juízo de gosto sobre a própria entrada falha por construção no caso que
        # importa — o rótulo do catálogo do provider NÃO é genérico ("Julgado - Julgado
        # improcedente o pedido" é específico, e errado). Quem decide isso é a TRAVA
        # MECÂNICA de `agent.py::_sem_corpo` (sem corpo E sem doc ⇒ tem_decisao=false),
        # que não depende de o modelo achar a frase feia.
        instrucoes.append(
            "- Sem doc anexo, você SÓ tem o snippet da publicação + metadata. NÃO INVENTE "
            "conteúdo: o snippet é o texto INTEIRO de que se dispõe, não um resumo de algo "
            "maior. Se o desfecho não está redigido AQUI, ele não está em lugar nenhum."
        )
    contexto_extra = (
        "\n\n=== INSTRUÇÕES PARA USO DO CONTEXTO ===\n" + "\n".join(instrucoes) if instrucoes else ""
    )

    texto = (mov.texto or "").strip()
    if len(texto) > _V4_MOV_TEXT_CAP:
        texto = texto[:_V4_MOV_TEXT_CAP] + "..."

    mov_meta = [f"id: {mov.mov_id}"]
    if mov.data:
        mov_meta.append(f"data: {mov.data}")
    if mov.tipo:
        mov_meta.append(f"tipo_origem: {mov.tipo}")
    mov_meta_s = "\n  ".join(mov_meta)

    return f"""Você é um extrator de FATOS NEUTROS de movimentações judiciais brasileiras.
Sua tarefa NÃO é julgar se algo é bom ou ruim para alguém — é RELATAR objetivamente o que
aconteceu. A composição dos polos já vem pronta no CONTEXTO DO PROCESSO abaixo; o seu
trabalho é identificar em QUAL POLO está cada ator citado no texto ('o agravante',
'o requerente', 'a executada' → 'ativo' ou 'passivo'). O julgamento é feito por outro
sistema.

REGRA DE OURO: emita fatos NEUTROS. NÃO escreva 'favorável'/'desfavorável'. Para recursos,
resolva QUAL POLO recorreu usando o CONTEXTO DO PROCESSO (recorrente_polo='ativo' ou
'passivo') e diga se foi provido — nunca relativo a 'cliente'/'parte'. Você não sabe quem
é o cliente.

{_contexto_processo_block(processo)}

{VOCAB_FAMILIA[fam]}

{TAXONOMIA_TIPO_DOC}

{_REGRAS_CRUS}

=== MOVIMENTAÇÃO ===
  {mov_meta_s}

  texto da publicação (snippet):
  {texto}{docs_section}{contexto_extra}

Extraia os fatos neutros no schema MovFactSheetCardV4. Preencha SÓ o que o texto sustenta;
o resto null."""
