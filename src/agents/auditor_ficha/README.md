# Auditor cego da ficha (S6)

O auditor é a última etapa antes de gravar a ficha. Ele roda depois do
redator (S4) e do validador fixo (S5). Ele lê a ficha e a confere contra os
autos (o núcleo e o índice navegável), o dossiê e o esqueleto da S3b. Ele não
reescreve a ficha. Ele devolve um veredito em dois baldes, e cada item traz a
prova de documento.

- Rota: `POST /ficha/auditar` (`src/api/routes/auditor_ficha.py`).
- Modelo: `model_for("ficha_auditoria_texto")`. O papel vem do registro do
  shared. O código não tem nome de modelo escrito à mão.
- Versão do prompt: `auditor_ficha_v3+<hash>`. O hash sai de `prompts_v3.py`,
  `prompts.py` e `schemas.py`.
- O request sem `nucleo` e `indice_navegavel` dá HTTP 422. O auditor sem autos
  (o v2) saiu.

| Arquivo | O que tem |
|---|---|
| `schemas.py` | Entrada e saída, com `extra="forbid"` |
| `checklist.py` | O checklist por bloco, com um ID por item. O prompt e `REGRAS_CONHECIDAS` saem dele |
| `prompts.py` | Os blocos do prompt (persona, dossiê, esqueleto, ficha, checklist, baldes, regra de decisão) e o prompt da rodada de correção |
| `prompts_v3.py` | Os prompts de navegação e de veredito. Eles montam os blocos de `prompts.py` |
| `agent.py` | A porta da rota e as regras do código: veredito, âncora, alertas, pendências e falha |
| `agent_v3.py` | As 2 fases, a conferência da prova e a regra do balde |

## Entrada

O schema fecha todas as chaves. Uma chave estranha devolve HTTP 422.

| Campo | Tipo | O que é |
|---|---|---|
| `ficha` | objeto | A ficha inteira, aprovada pela S5 |
| `esqueleto` | objeto | Os fatos que a S3b fixou com código: valor, datas, etapa, status, tags. É a verdade fixa |
| `dossie` | texto | O dossiê congelado. Vazio: o agente não audita |
| `tipo_ficha` | texto | O tipo da S2 (`nova_apolice`, `substituicao_fianca`, ...) |
| `trilho` | texto | `carf`, `estadual`, `ef`, `acoes_contribuinte` ou nulo |
| `nucleo` | objeto | Obrigatório. A leitura obrigatória, a mesma do redator v5 |
| `indice_navegavel[]` | objeto | Obrigatório. O que mais existe nos autos. O auditor abre com ferramenta |
| `trilha_leitura[]` | `{slot, doc_id, paginas, trecho_apoio}` | O que o redator v5 leu. Pode vir vazia |
| `gabarito` | objeto | Sempre recusado com HTTP 422 (Livro §10.2) |
| `alertas[]` | `{codigo, texto}` | O que o código já sabe. O auditor responde cada um |
| `relatorio_s5[]` | `{id, nivel, campo, mensagem, valor}` | Os avisos da S5. O auditor não os repete |
| `licoes[]` | texto | Linhas do `LICOES.md` da S6 |
| `provider`, `model` | texto, opcional | Override. O default é o papel |

Normalização da entrada. O cliente `garantis_shared/fichas/auditor_ficha.py`
manda o dossiê como objeto. A entrada o converte em texto JSON. A entrada
também aceita um alerta como texto simples (o código fica `AL1`, `AL2`, ...) e
o `relatorio_s5` como o objeto `Relatorio` (`{erros, avisos}`). As chaves do
formato v1 (`ficha_json` e `tipo`) dão HTTP 422.

## Saída

```json
{
  "success": true,
  "veredito": "aprovada | aprovada_com_correcoes | retida",
  "balde1": [{"campo": "", "motivo": "", "regra": "", "correcao_sugerida": "<= 300"}],
  "balde2": [{"campo": "", "pendencia": "", "grau": "alta | media | baixa",
              "evidencia": "", "recomendacao": ""}],
  "nao_confirmado": [""],
  "alertas_respondidos": [{"codigo": "", "resposta": "confirmado | refutado", "motivo": ""}],
  "divergencias_gabarito": [{"campo": "", "ficha": "", "gabarito": "",
                             "e_erro": true, "motivo": ""}],
  "aprovado": true,
  "auditor_enabled": true,
  "modelo": "",
  "reprovacoes": [{"campo": "", "motivo": "", "regra": ""}],
  "pendencias": [],
  "erros_validacao": [],
  "rodadas": 1,
  "prompt_version": "auditor_ficha_v3+<hash>",
  "model": "",
  "cost_usd": 0.0,
  "error": null
}
```

Os campos `aprovado`, `reprovacoes` e `pendencias` são do contrato v1. O
código deriva os 2 primeiros:

- `aprovado = veredito != "retida"`.
- `reprovacoes = balde1`, só com `campo`, `motivo` e `regra`.

O `pendencias` fica vazio no sucesso. O shared lê o `balde2` inteiro e o leva à
lista única dos alertas da ficha (`meta.alertas_esteira`). O balde 2 em texto
no `pendencias` repetia o achado na caixa de pendências do painel, e a linha
"Ficha RETIDA" contradizia a esteira, que não retém a ficha. Na falha, o
`pendencias` diz por que a ficha não foi auditada.

Falha. Se a chamada falha, a rota devolve HTTP 200 com `success=false`,
`veredito=null`, `aprovado=false` e `auditor_enabled=false`. Este é o estado
"não auditada". Ele não é aprovação nem reprovação.

## Os dois baldes

A regra vem do Livro da Ficha, §10.2 (S21).

**Balde 1: corrige.** Erro objetivo e inequívoco. O redator corrige o erro
com outro texto no mesmo campo. O item volta à S4.

| Exemplo | Regra |
|---|---|
| A prosa diz "sessão de 22/09/2026". O dossiê diz sessão em 18/06/2026 e publicação em 22/09/2026 | D-01 |
| A prosa cita "por 5 votos a 3". O dossiê só diz "por maioria" | V-02 |
| O bullet diz "a inscrição acontecerá em breve" | TX-10 |
| A prosa diz R$ 124 milhões. O esqueleto diz R$ 12,48 milhões | V-01 |
| O merito diz "em encerramento" e o pipeline diz "Cobrança" | F-01 |

**Balde 2: pendência, não toca.** Juízo de substância, com argumento dos dois
lados, ou mudança na leitura comercial. O item nunca vai ao
redator. Ele vai ao `meta`.

| Exemplo | Grau |
|---|---|
| O esqueleto marca a Cobrança, mas o dossiê traz "Defiro o processamento do Recurso Especial" | alta |
| O número tem a série 903xxx: pode ser PER/DCOMP de restituição (KC-01) | alta |
| O valor do esqueleto parece a base de cálculo, não o crédito | media |
| A consulta PGFN tem mais de 30 dias (DA-03) | baixa |

**O código calcula o veredito.** O modelo não decide.

| Baldes | Veredito |
|---|---|
| Algum item do balde 2 com grau `alta` | `retida` |
| Balde 1 com itens e nenhum balde 2 `alta` | `aprovada_com_correcoes` |
| Balde 1 vazio e nenhum balde 2 `alta` | `aprovada` |

Regras do código sobre a saída do modelo:

1. Um item do balde 1 sem `campo` ou sem `motivo` sai. Ele não é acionável.
2. Uma `regra` fora de `REGRAS_CONHECIDAS` fica, com a marca
   `(ancora nao reconhecida)`. Sumir com o item seria aprovar em silêncio.
3. Um item do balde 1 com regra "só balde 2" (KC-*, T-02, T-06, S-02 a S-04,
   DA-03, F-02) vai ao balde 2 com grau `media`.
4. Se o modelo manda um `veredito` diferente, o código vence e registra no log.

## Validação da saída e rodada de correção (422)

O código valida a saída do modelo. Cada erro tem o formato
`{campo, erro, valor_anterior}` (plano, Parte 1.2, item 4). Estes casos são
erro:

- JSON inválido, chave estranha, `grau` ou `resposta` fora do enum,
  `correcao_sugerida` com mais de 300 caracteres.
- Um alerta sem resposta, ou uma resposta a um código que não existe.
- Uma `divergencias_gabarito` com item: o auditor nunca recebe gabarito.
- As regras de prova do v3 (seção v3, abaixo).

Com erro, o agente manda ao modelo a resposta anterior e a lista de erros, com
o título "422". O agente dá no máximo 2 rodadas (`MAX_RODADAS`). Se a 2a
rodada também falha, a resposta é a falha "não auditada", com `error`
começando por "422" e a lista em `erros_validacao`. O custo das 2 rodadas soma.

## O checklist completo

Fonte: `docs/livro-da-ficha/compilado/checklist-auditor-ficha.md` do
carf-pipeline (`origin/main`, 22/10/2026), mais as lições do
`FEEDBACK-INSPETOR.md` (R1 a R27, S1 a S4) e do `BRIEF-REVISOR.md`.

O compilado não tem ID por item. Em 22/10/2026 cada item ganhou um ID com o
prefixo do bloco. A coluna "Balde" diz onde o item cai: `1`, `2` (só balde 2)
ou `1|2` (a regra geral decide).

O que saiu do compilado, e por quê:

| Saiu | Por quê |
|---|---|
| Limite de caracteres, enum, data ISO, DV de CNPJ, CDA abreviada, lista negra E14/E19, taxa e prêmio, número de bullets, "Garantis", fornecedor, "não consultada", "remanescente", cifra em `valor.descricao` | A S5 cobre com regra fixa (`docs/fichas/11-S5-validacao.md` do shared). O auditor confere só a forma nova. A regex não pega essa forma |
| Selic por fórmula, mês desconhecido = junho, duplo cálculo | É código da S3 |
| Recontagem depois da edição | É a S5 |
| Ficha regenerada depois das correções | É o S7 e o worker |
| Bloco 9 (render) e bloco 10 (lote) | O auditor lê o JSON de 1 ficha. Ele não vê o PDF nem o lote |

`REGRAS_CONHECIDAS` = os IDs abaixo + os IDs do Livro que o v1 aceitava (S7,
S40, VAL-15, E14/S13, ...).

### Bloco 0. Kill-checks: o caso deveria existir?

| ID | Balde | Item | Origem |
|---|---|---|---|
| KC-01 | 2 | Natureza do processo. PER/DCOMP de restituicao ou ressarcimento NAO gera ficha: e credito DO contribuinte. Sinal forte: serie 9xxxxx, 903xxx, 940xxx ou 900xxx no numero. | §0.2 · TIP-11, S6, B05-24, B05-25 |
| KC-02 | 2 | Quem ganhou. O classificador da base pode estar invertido (voto do relator vencido). Com Recurso de Oficio no bloco, leia o dispositivo. 'RO nao conhecido' NAO e vitoria do contribuinte. | §3.4 · B22, S9 |
| KC-03 | 2 | Debito pago, parcelado, transacionado ou com apolice ja existente no dossie. | §10.5 · B05-24 |
| KC-04 | 2 | Porte e capital muito abaixo de R$ 50 milhoes: ressalva de subscricao. Grau baixa, sempre. Apetite e decisao humana, nunca motivo para reter. | §10.5 · B05-24 + §10.4 · S38, A27 |
| KC-05 | 2 | O mesmo debito aparece no dossie por outra frente (CARF, CDA, CNJ). Dedupe por DEBITO, nao por chave de origem. | §10.5 · S37, TIP-07 |
| KC-06 | 2 | Substituicao: so carta VIGENTE vira ficha. Data-fim no passado = descarte. SG protocolado ha pouco = janela fechada. 'Carta fianca' e candidato, nao fato. Nunca ficha contra carta da propria Daycoval. | §10.5 · A17-A20 + §0.2 · A22 |
| KC-07 | 2 | Uma ficha por oportunidade. Consolidar so com os 3 eixos iguais: mesmo contribuinte, mesmo merito ou fato gerador, mesmo estado processual. | §0.1 · TIP-01, S36 + R27 |

### Bloco 1. Header e identidade

| ID | Balde | Item | Origem |
|---|---|---|---|
| H-01 | 1|2 | Quem e o devedor HOJE? Incorporacao, venda de ativo, nova razao social. Ficha para a parte errada e inutil. | §1 · A23 |
| H-02 | 1 | CNPJ do estabelecimento certo (o DV e da S5). O auto pode ser contra uma filial: o numero da ficha tem de ser o do dossie. | §1 · CON-14, S24, B05-35 |
| H-03 | 1 | Processo judicial E administrativo quando os dois existem no dossie, judicial primeiro. | §1 · B05-07 |
| H-04 | 1 | EF: os 3 numeros aparecem e sao explicados (EF, CARF/TIT, divida ativa). | §1.3 · CON-01 |
| H-05 | 1 | Cada tag tem lastro no dossie. 'voto_qualidade' so com voto de qualidade real. Multa qualificada so com 150%. Tag errada e afirmacao errada. | §1.1 · S43 + R22 |
| H-06 | 1|2 | Tag ou slot 'triagem' so com incerteza REAL de garantia. Valor fechado em CDA confirmada nao e triagem. | §1.1 · S43 |
| H-07 | 1 | Substituicao: o banco emissor no topo e o banco que o dossie mostra. | §1.2 · A13 |

### Bloco 2. Valor (o que mais custa errar)

| ID | Balde | Item | Origem |
|---|---|---|---|
| V-01 | 1|2 | O valor do ESQUELETO e a verdade fixa. A prosa que diz outro valor, outra origem ou outra natureza do numero vai ao balde 1. Se o proprio valor do esqueleto parece errado diante do dossie, e balde 2. | plano S3/S3b, 21/10/2026 |
| V-02 | 1 | Reprodutibilidade: todo numero da prosa (valor, quorum, percentual, numero de acordao, votos) esta no dossie ou no esqueleto. Numero que nao esta la e invencao, mesmo plausivel. | §2.1 · VAL-15 |
| V-03 | 1|2 | Base de calculo NAO e credito tributario. Total de saidas ou 'o maior valor do documento' apresentado como credito e o erro numero 1 da IA. | §2.2 · S2, B05-06 |
| V-04 | 1|2 | Provimento parcial: o valor e o saldo MANTIDO, nunca o lancamento cheio. | §2.2 · S5 |
| V-05 | 1|2 | Natureza bate com a composicao: AI = principal + multa + juros. DCOMP de debito nao homologado = tributo + juros, SEM multa de oficio. | §2.3 · VAL-12, S6 |
| V-06 | 1 | Multa citada na ficha com a ancora juridica do dossie. No TIT, a alinea do art. 85 da Lei 6.374/89 certa (o art. 85-B e distrator). | §2.3 · B05-02 + §2.6 · S27 |
| V-07 | 1|2 | Estimativa rotulada como estimativa. Valor exato so com fonte primaria. Valor desconhecido com teto explicado PASSA. Numero inventado com cara de exato, nao. | §2.2 · VAL-08 + §2.4 · S3, VAL-14, S25 + R15 |
| V-08 | 1 | A 1a frase de valor.descricao diz O QUE o numero e: auto integral, saldo mantido, CDA consolidada, piso. Nunca um apresentado como o outro. | §2.5 · S4/E22 + R13 |
| V-09 | 1 | Substituicao: valor exato, enquadrado como o valor da garantia, sem hedge e sem afirmar que o valor atual esta errado. | §2.8 · VAL-11, A14 |

### Bloco 3. Timeline: a etapa corrente e a real?

| ID | Balde | Item | Origem |
|---|---|---|---|
| T-01 | 1|2 | A etapa em_andamento do esqueleto e a real? Recurso pendente: a etapa dele e a corrente. Etapa futura marcada como atual e o erro de substancia mais caro do acervo. A prosa segue o esqueleto (balde 1). A discordancia com o proprio esqueleto e balde 2. | §3.3 · S11 |
| T-02 | 2 | Esgotou o CARF: a corrente e a Cobranca. Caso a caso, so com esgotamento inequivoco. Esgotamento duvidoso e balde 2. | §3.3 · TML-01, TML-02 + R11 |
| T-03 | 1 | Escala pos-CARF: 'Em Encerramento'/CENCOP/COJUL e formalizacao, 'Expedido para PGFN' e inscricao a caminho, CDA inscrita e divida ativa. Nao promover um estagio ao seguinte. | §3.3 · S12 |
| T-04 | 1|2 | DRJ: processo no CARF quer dizer DRJ desfavoravel (default forte). So desviar com o dispositivo da DRJ no dossie. | §3.3 · S31 |
| T-05 | 1|2 | O estado vem do ultimo ato DECISORIO, nunca do ultimo movimento de fila (triagem, expedicao, distribuicao, pauta, ata retificada). Resolucao = diligencia (processo vivo). Acordao = merito. | §3.4 · TER-06, S47 |
| T-06 | 2 | A peca lida INTEIRA: 'Indefiro o processamento do recurso' + 'enviado para a Cobranca' = esgotado. 'Defiro o processamento do Recurso Especial' = vivo. Nunca decidir por trecho, rotulo ou status.percentual. | §3.4 · S46 |
| T-07 | 1 | Instancia pelo NUMERO e cabecalho do acordao, nunca pelo rotulo. Acordao 9xxx ou 'Turma da CSRF' = CSRF. 'Xa TO-Xa Camara' = CARF. 'DRJ-XXX' = DRJ. | §3.4 · S10 |
| T-08 | 1 | Sujeito processual de cada movimento: contribuinte, solidario, Fazenda, de oficio. Inadmissao de recurso DA FAZENDA nao e derrota do contribuinte. Agravo herda a autoria do RE anterior. | §3.4 · S30 + BRIEF-REVISOR |
| T-09 | 1|2 | Embargos pelo VERBO do dispositivo: acolhidos COM efeitos infringentes reabrem. Rejeitados, nao conhecidos ou acolhidos SEM infringentes sao transparentes. | §3.4 · S29 |
| T-10 | 1 | Embargos, diligencia e CENCOP vao no SUBTITULO, nunca como etapa propria. | §3.1 · B03, S32 |
| T-11 | 1 | 'Nao conhecido' NAO e 'negado no merito'. A prosa que troca um pelo outro erra o fato. | §5.1 · TER-04 |

### Bloco 4. Datas

| ID | Balde | Item | Origem |
|---|---|---|---|
| D-01 | 1 | ultima_decisao.data e a data da SESSAO, nunca a da publicacao ou da intimacao. E o erro de data mais recorrente do acervo. | §4 · S7 |
| D-02 | 1 | Coerencia campo x texto: um campo estruturado diz uma data e a prosa diz outra. Reprove o campo de TEXTO que diverge do dossie. | §4 · S40 |
| D-03 | 1 | Hierarquia da fonte de data: capa do acordao ou despacho > andamento cru > timeline derivada. A prosa usa a fonte de maior hierarquia do dossie. | §3.4 · S8 |
| D-04 | 1 | ultima_decisao e DECISAO de merito (acordao), nao despacho de admissibilidade. ultima_ocorrencia e o andamento POSTERIOR a decisao, com outra data. | FEEDBACK-INSPETOR S3 + R16 |

### Bloco 5. Slot central (termometro, triagem, fianca)

| ID | Balde | Item | Origem |
|---|---|---|---|
| S-01 | 1|2 | O termometro e o do ESQUELETO (regua fixa da S3b). A prosa que narra outra temperatura vai ao balde 1. A discordancia com a regua e balde 2. | §5.1 · S35, S9 + plano S3b |
| S-02 | 2 | A regua: muito_quente = esgotado de fato (CDA, agravo barrado ou RE negado no merito pela CSRF). quente = perdeu, mas cabe um passo formal. morno = perda sem bola com o contribuinte. frio = processo vivo. | §5.1 · TER-03, B05-36 |
| S-03 | 2 | Na duvida sobre ESGOTAMENTO, rebaixa. Esgotamento certo e duvida so de apetite: sobe uma casa. | §5.1 · TER-05, B08 |
| S-04 | 2 | estado_da_bola: AGUARDA_FISCO sai do lote de cacada, mesmo com rotulo quente. Quem nao tentou a ultima instancia nao envia. | §5.1 · TER-08, TER-01, TER-02, TER-07 |
| S-05 | 1|2 | Substituicao: bloco da carta de fianca coerente com o dossie (banco, vigencia). Numero e valor de face ausentes sao gap de FONTE, aceitavel com a nota interna. | §5.3 · A43, A43b |
| S-06 | 1 | Substituicao: nenhuma afirmacao de gap ou insuficiencia da carta e nenhuma conviccao absoluta sobre o deferimento. A S5 pega a forma literal. Voce pega a forma nova. | §5.3 · A45, A46 |

### Bloco 6. Bullets e texto do cliente

| ID | Balde | Item | Origem |
|---|---|---|---|
| TX-01 | 1 | Cada bullet e autocontido e diz o que aconteceu e o que isso significa para a garantia. | §6 · S49 |
| TX-02 | 1 | Nova apolice: o 4o bullet e o aviso de timing. O evento futuro conhecido do dossie esta la? | §6 · B05-37, A20 |
| TX-03 | 1 | Substituicao: cada bullet responde a uma das 6 perguntas (apresentacao, movimentacoes, ainda ativa, SG apresentado, ainda necessaria, faz sentido dado o tempo). | §6.1 · A20f, A21 |
| TX-04 | 1 | Nenhum bullet obvio ('e usuaria de seguro garantia', 'empresa de grande porte'). | §6 · B07 + R5 |
| TX-05 | 1 | Achado que nao muda valor, temperatura, tipo ou timing nao vira bullet. | §6 · B05-43, CON-11 |
| TX-06 | 1 | Ressalva interna de subscricao nao aparece no texto do cliente, nem parafraseada. A S5 pega a copia literal da nota interna. | §6 · CON-04 + §10.4 · S38, A24 |
| TX-07 | 1 | Persona de subscritor: comentario so factual. Sem vocabulario de vendedor ('janela tipica de contratacao', 'oportunidade impar', 'momento estrategico', 'captura', superlativo). | §7 · S15, B05-09, B05-10 + R18 |
| TX-08 | 1 | DISPOSITIVO x ALEGACAO DA PARTE x INFERENCIA NOSSA. Numero que no dossie esta na sintese das alegacoes da defesa nao e 'o que a decisao registra'. Alegacao se escreve como alegacao. Inferencia se marca como inferencia. | §7 · S15 + R20 |
| TX-09 | 1 | Nada do nosso bastidor: vocabulario de esteira, quem pediu, prioridade, dificuldade NOSSA de obter documento, mecanica de calculo. A S5 pega a forma literal. Voce pega a forma nova. | §7 · S14, B05-12 + R1-R4 |
| TX-10 | 1 | Linguagem deterministica sobre o futuro ('acontecera em breve', 'o proximo passo sera'). A S5 pega a lista negra. Voce pega a forma nova. | E14/S13 + R20 |
| TX-11 | 1 | Cada fato tem UM dono. O mesmo fato dito em 3 ou 4 campos (esgotamento no bullet, no merito, na ocorrencia e no pipeline) e defeito. Bullet que repete o campo ao lado nao informa nada. | R16 + FEEDBACK-INSPETOR S1 |
| TX-12 | 1 | Escopo do processo: nada de apolices da empresa, outras dividas ativas da raiz, perfil comercial ou relacionamento. | R5, R6, R10 |

### Bloco 7. Divida ativa e ausencias

| ID | Balde | Item | Origem |
|---|---|---|---|
| DA-01 | 1 | A CDA citada casa pelo NUMERO DO PROCESSO ADMINISTRATIVO desta ficha, nao por qualquer CDA do CNPJ. | §8 · TIP-13 + R9 |
| DA-02 | 1 | Tres estados da consulta: (a) consultado e sem inscricao = 'Nao ha', com data. (b) consultado e defasado = o que a consulta de DD/MM mostrou. (c) NUNCA consultado = 'sem registro na base consultada', jamais 'nao tem'. | §8.1 · S16 + R8 |
| DA-03 | 2 | Frescor: ausencia (de CDA, EF ou garantia) com consulta anterior ao evento terminal ou com mais de 30 dias. Pendencia, nao correcao. | §8.2 · S39 + §8 · TIP-14 |
| DA-04 | 1|2 | Ausencia de garantia afirmada sem verificar anulatoria ou MS do contribuinte no dossie. | §8.3 · B05-18, TIP-15, TIP-16 |
| DA-05 | 1 | Achado judicial so contradiz a ficha se o polo passivo e a empresa E o processo se vincula AQUELE credito. Garantia de outro debito nao e deste. | §8.3 · S19, S18 |
| DA-06 | 1 | Metadado de classe processual e sinal, nunca conclusao. Ausencia na API nao prova inexistencia. | §8.3 · TIP-17, PRO-15 |
| DA-07 | 1 | Ficha TIT: 'sem execucao fiscal' e INFERENCIA e exige hedge no texto. | §8.4 · S17 |
| DA-08 | 1 | Absoluto sobre ausencia sem data e fonte ('nao tem apolice', 'nao ha acao judicial'). A S5 avisa a forma literal (A31). Voce pega a forma nova. | A31/S17 |

### Bloco 8. Coerencia cruzada e fechamento

| ID | Balde | Item | Origem |
|---|---|---|---|
| F-01 | 1 | Passada final: pipeline, texto, valor, termometro e datas contam a MESMA historia. Execucao ajuizada nao e 'iminente'. Um fato com 2 versoes em 2 campos: reprove o campo que diverge do dossie. | §10.3 · S40 |
| F-02 | 2 | Conexos: a ficha decidiu onde eles entram (corpo, nota interna ou lacuna declarada)? | §7 · S41, B21 |
| F-03 | 1|2 | Nota interna, lida SO NO FIM: tem a secao 'nao confirmado / limitacoes'? Ela contradiz o corpo? | §10.4 · S42 + §10.2 · S20 |
| F-04 | 1|2 | Gabarito: a ficha diverge da ficha local aprovada do mesmo processo em FATO (data, valor, etapa, fase, quem recorreu)? Redacao diferente nao e divergencia. | §10.6 · B25 + plano 1.3 |

## O prompt

`prompts_v3.py` monta 2 prompts: o de navegação (fase A) e o de veredito
(fase B). O de veredito usa os blocos de `prompts.py` nesta ordem: persona,
dossiê, esqueleto, ficha, trilha, núcleo, índice, leituras, contexto, S5,
alertas, lições, achados do código, formato, checklist, baldes, regras de
prova e regra de decisão. A regra de decisão fica por último. Cada bloco de
dado vai cercado por um fence com token aleatório.

## O que mudou do v1 para o v2, e por quê

Histórico. O v2 sem autos saiu. O v3, abaixo, é o único caminho.

Decisão de 22/10/2026 (plano "ficha por IA", Partes 1.2, 1.3 e 3-S6).

| v1 | v2 | Por quê |
|---|---|---|
| Saída `{reprovacoes}`. Aprovado = lista vazia | Veredito em 2 baldes | O Livro (§10.2) separa erro objetivo de juízo de substância. Substância não volta ao redator |
| O modelo decidia, por omissão | O código calcula o veredito | Determinismo máximo (plano 1.2) |
| 20 regras soltas (S7, S40, VAL-15, ...) | O checklist inteiro, 9 blocos, 68 itens com ID | O compilado do Livro é a fonte. O v1 tinha só uma parte |
| Só ficha e dossiê | + esqueleto, gabarito, alertas, relatório da S5, lições | Esqueleto é verdade fixa. Gabarito é o 3o juiz (plano 1.3). Alertas e S5 evitam trabalho repetido |
| Saída inválida: falha direta | 1 rodada de correção (422) | Plano 1.2, item 4 |
| `extra="ignore"` | `extra="forbid"`, com tradução das 3 chaves do shared | Schema fechado (plano 1.2, item 3) sem quebrar o cliente de hoje |
| `max_tokens` 8192 | 16384 | A saída v2 tem 5 listas |

O que ficou igual: a persona "você confere, não reescreve", "na dúvida,
reprove" só para fato e "na dúvida, aprove" para estilo, sem ferramentas, o
fence com token aleatório, temperatura 0 e o papel do modelo.

Tensão conhecida: o Livro diz "nunca dê ao auditor as respostas esperadas"
(§10.2). O plano 1.3 pede o gabarito como 3o juiz. O prompt põe o gabarito
depois da ficha e manda conferir a ficha primeiro.

## v3 (agente): o auditor abre os autos para refutar

Card 869ffv22t. Decisão do Alfredo de 23/10/2026: "núcleo obrigatório + índice
navegável; o auditor vira v3 como agente". Código em 23/10/2026.

### Quando o v3 liga

A rota é `POST /ficha/auditar`. Todo request válido é v3: o schema exige
`nucleo` e `indice_navegavel`. O shared manda os 2 sempre, na S6 do workflow e
no executor local. O request sem eles dá HTTP 422, e o shared grava a ficha
como "não auditada", com `erro_contrato`.

O v2 não tinha ferramenta, de propósito: o verificador com ferramenta deu mais
falso-positivo. O v3 contém esse risco com 2 regras do código. Cada acusação
traz prova de documento, e uma acusação sem prova não fica no balde 1.

### Entrada: o v2 mais 3 chaves

- `nucleo`: o mesmo do redator v5 (seção v5 do `ficha_writer/README.md`). A
  forma é a do shared 1.826 (`v2.montar_nucleo`).
- `indice_navegavel`: o mesmo do redator v5.
- `trilha_leitura`: a trilha que o redator v5 devolveu,
  `[{slot, doc_id, paginas, trecho_apoio}]`. Pode vir vazia.

Regras do schema:

- O v3 exige `nucleo` e `indice_navegavel`. Meio v3 dá 422.
- O v3 NUNCA recebe `gabarito` (Livro §10.2). Um request v3 com `gabarito` dá 422.
- Chave a mais no topo do request dá 422, como no v2.
- Dentro do `nucleo` e no item do índice, chave desconhecida vira log
  (`FICHA_NUCLEO_CHAVE_IGNORADA`), não 422. Os modelos são os do redator v5
  (23/10/2026, depois do 422 da rodada IRB 1481420).

### As 2 fases

1. **Fase A (navegação), sem schema.** O auditor abre os documentos que o
   redator citou na trilha, e outros, com as ferramentas do redator v5. O
   prompt manda procurar o trecho que CONTRADIZ a ficha.
2. **Fase B (veredito), JSON.** A saída do v2, com prova em cada item e
   `fatos_conferidos`. O código confere a saída e pede 1 correção (as `MAX_RODADAS = 2`
   do v2).

Budget da fase A: 20 chamadas por ficha, 5 por documento, 3 páginas cruas por
documento, circuit breaker depois de 3 falhas seguidas.

### Saída: o v2 mais 4 chaves

Cada item do `balde1` e do `balde2` ganha 2 chaves:

```json
{"campo": "bullets[0]", "motivo": "...", "regra": "D-01", "correcao_sugerida": "...",
 "prova": {"doc_id": "carf:recurso.pdf", "pagina": 2,
           "trecho": "O recurso especial não foi admitido em 01/09/2026."},
 "sem_prova_no_doc": false}
```

A resposta ganha:

```json
{
  "fatos_conferidos": [
    {"slot": "bullets[0]", "doc_id": "carf:recurso.pdf", "confere": false,
     "motivo": "o despacho diz não admitido"}
  ],
  "documentos_lidos": ["carf:recurso.pdf"],
  "chamadas_ferramenta": 1,
  "budget_esgotado": false
}
```

Os campos v1 `aprovado` e `reprovacoes` continuam derivados, como no v2. O
`pendencias` fica vazio no sucesso. `prompt_version` = `auditor_ficha_v3+<hash>`.

### Regras duras (no código)

1. Cada item dos baldes traz `prova` {doc_id, pagina, trecho} OU
   `sem_prova_no_doc: true`. Nunca os dois e nunca nenhum.
2. A prova cita um documento do núcleo ou um documento do índice que o auditor
   leu na fase A. Com o texto disponível, o trecho está na página citada.
3. Um fato "contradito" sem prova de documento NÃO fica no balde 1. O código
   move o item ao balde 2 com grau `media`. Ele vira pendência e não retém a
   ficha.
4. Todo slot da trilha do redator tem um item em `fatos_conferidos`. Silêncio
   não aprova. Todo `confere=false` tem um item no balde 1 ou no balde 2 do
   mesmo campo. O `doc_id` do fato existe no núcleo ou no índice.
5. `divergencias_gabarito` fica vazio.
6. As regras do v2 continuam: o código calcula o veredito, a regra fora do
   checklist leva a marca "(ancora nao reconhecida)", e o item "SÓ balde 2" vai
   ao balde 2.

Saída com erro depois de 2 rodadas: `success=false`, `aprovado=false`,
`auditor_enabled=false` e `erros_validacao[]`. É o estado "não auditada" do v2.

### O que o shared tem de mandar

O request do v2 sem `gabarito`, mais:

- `nucleo`: o mesmo objeto que foi ao redator v5.
- `indice_navegavel`: a mesma lista que foi ao redator v5.
- `trilha_leitura`: a `trilha_leitura` da resposta do redator v5, sem mudança.

O shared lê `fatos_conferidos` e as provas dos baldes para o `meta`.

### Arquivos

| Arquivo | O que tem |
|---|---|
| `agent_v3.py` | As 2 fases, a conferência da prova e a regra do balde |
| `prompts_v3.py` | Os prompts de navegação e de veredito. Reusa os blocos do v2 por import |
| `schemas.py` | `ProvaDoc`, `ItemBalde1V3`, `ItemBalde2V3`, `FatoConferido`, `SaidaAuditorV3` e os campos novos |

A navegação é o módulo `ficha_writer/ferramentas.py`, o mesmo do redator v5.

### Decisões de classe A (DECIDI-SOZINHO, 23/10/2026)

- Meio v3 dá 422: o v3 precisa dos autos.
- A prova de um documento do índice exige que o AUDITOR tenha lido o documento.
  A leitura do redator não conta.
- Todo slot da trilha precisa de conferência. Sem essa regra, o auditor
  aprovaria em silêncio.
- O teto de 5 chamadas por documento vale também no auditor.
- O item movido ao balde 2 pela regra 3 leva `sem_prova_no_doc=true` e uma
  recomendação para um humano conferir nos autos.

### Testes

`tests/test_auditor_ficha_v3.py` (sem rede e sem LLM). O teste de contrato com o
shared usa `tests/fixtures/nucleo_shared_1826.json`.

`tests/test_auditor_ficha_so_v3.py` lê as chaves que o shared manda
(`CHAVES_REQUEST_V2`, no wheel pinado) e prova 3 coisas. O corpo do shared
valida. O corpo sem `nucleo` ou sem `indice_navegavel` dá 422. Os símbolos do
v2 não voltam.

## Como testar

```bash
python -m pytest -q -p no:cacheprovider tests/test_auditor_ficha.py \
  tests/test_auditor_ficha_v3.py tests/test_auditor_ficha_so_v3.py
```

Os testes não usam rede. Um objeto falso responde no lugar do LLM.
