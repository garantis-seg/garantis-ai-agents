"""L2 PROSA — passe de redacao. Testa as partes DETERMINISTICAS (sem LLM):
o prompt (so fatos, sem o nivel e sem blocos de decisao), o fallback template
(sempre limpo) e o guard.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from src.agents.merito_synthesis import redacao
from src.agents.merito_synthesis.prose_lint import lint, lint_tela
from src.agents.merito_synthesis.prompts import (
    _FILTRO_SEM_NIVEL,
    _build_filtro_redacao,
    build_redacao_prompt,
)
from src.agents.merito_synthesis.redacao import (
    _corrective_block,
    _dominant_decisao,
    _ensure_complete,
    _facts2cell,
    _template_prose,
)
from src.agents.merito_synthesis.schemas import RedacaoRequest


def _req(risco="Medio", procs=None, motivo=None):
    return RedacaoRequest(
        merito_id=1, risco_final=risco, motivo_da_faixa=motivo, razao_social="ACME LTDA",
        cnpj_principal="12345678000190",
        processo_syntheses=procs or [{
            "processo_numero": "0001234-56.2020.8.26.0100",
            "decisao_vigente": {"sentido": "desfavoravel", "instancia": "1g",
                                "recorrida": True, "transito_certificado": False},
        }],
    )


# ── Prompt ─────────────────────────────────────────────────────────────────


def test_o_nivel_nao_entra_no_prompt():
    """Com o nivel na mao, o modelo procura um motivo nos fatos, e acha o aceite da garantia."""
    ps = {build_redacao_prompt(_req(risco=r)) for r in ("Baixo", "Medio", "Alto", "Altissimo")}
    assert len(ps) == 1
    p = ps.pop()
    for ensina in ("O nivel de risco em portugues", "O risco\ne Medio", "risco no minimo Medio",
                   "sustenta, no minimo,\n  risco Medio"):
        assert ensina in _build_filtro_redacao() and ensina not in p, ensina


def test_o_filtro_fica_no_fim_e_perde_so_os_trechos_do_nivel():
    """Trecho da tabela que nao casa com o filtro vira troca inerte."""
    for velho, _ in _FILTRO_SEM_NIVEL:
        assert _build_filtro_redacao().count(velho) == 1, velho
    p = build_redacao_prompt(_req())
    filtro = p[p.index("<filtro_redacao_advogado>"):p.index("</filtro_redacao_advogado>")]
    assert "LISTA B — NUNCA escreva" in filtro and "AUTO-CHECAGEM ANTES DE EMITIR" in filtro
    assert p.index("=== O QUE ESCREVER") < p.index("<filtro_redacao_advogado>")
    assert p.rstrip().endswith("O texto sem acento é um erro.")


def test_o_motivo_da_regra_entra_no_prompt_so_quando_vem():
    motivo = "ainda não há decisão de mérito contra o Tomador"
    com, sem = build_redacao_prompt(_req(motivo=motivo)), build_redacao_prompt(_req())
    assert f'lê esta conclusão: "{motivo}"' in com
    assert "O QUE O LEITOR JÁ LEU" not in sem


@pytest.mark.parametrize("dv, linha", [
    ({"garantia_acionada_tier": "ordem_judicial", "garantia_data_atual": "2022-07-20"},
     "2022-07-20 | o juízo mandou acionar a garantia | processo 0001234-56.2020.8.26.0100"),
    ({"garantia_acionada_tier": "seguradora_paga"},
     "(sem data) | a seguradora pagou ou se dispôs a pagar | processo 0001234-56.2020.8.26.0100"),
    ({"garantia_data_atual": "2022-07-20", "garantia_status_atual": "aceito"}, None),
    (None, None),
])
def test_o_acionamento_da_garantia_entra_no_prompt(dv, linha):
    p = build_redacao_prompt(_req(procs=[{"processo_numero": "0001234-56.2020.8.26.0100", "decisao_vigente": dv}]))
    assert ("=== A GARANTIA FOI ACIONADA" in p) == bool(linha)
    assert linha is None or linha in p


def test_prompt_does_not_redecide():
    """O passe NAO re-decide: nada de matriz/escala/protocolo/consistency check."""
    p = build_redacao_prompt(_req())
    assert "ESCALA EXPLICITA" not in p
    assert "CONSISTENCY CHECK" not in p
    assert "PROTOCOLO" not in p
    assert "voce nao classifica, nao avalia e nao conclui nada" in p


def test_prompt_carries_facts():
    p = build_redacao_prompt(_req())
    assert "ACME LTDA" in p
    assert "0001234-56.2020.8.26.0100" in p


# ── Template fallback (guaranteed clean) ───────────────────────────────────


@pytest.mark.parametrize("risco", ["Baixo", "Medio", "Alto", "Altissimo"])
def test_template_always_clean(risco):
    card = _template_prose(_req(risco=risco))
    # nenhum campo de prosa vaza List-B nem fala do nivel
    for f in ("justificativa", "narrativa_executiva", "contribuicao_no_risco",
              "decisao_justificativa_breve"):
        assert lint_tela(card[f]) == [], (risco, f, card[f])
    for pp in card["proximos_passos_provaveis"]:
        assert lint_tela(pp) == []
    assert card["proximos_passos_provaveis"]


_PN = "0009999-00.2019.8.26.0100"


@pytest.mark.parametrize("dv, esperado", [
    ({"sentido": "desfavoravel", "transito_certificado": True},
     "A decisão de mérito foi desfavorável ao tomador, já transitada em julgado e sem recurso pendente"),
    ({"sentido": "favoravel", "transito_certificado": True, "instancia": "stj"},
     "A decisão de mérito foi favorável ao tomador no STJ e já transitou em julgado"),
    ({"sentido": "desfavoravel", "natureza": "interlocutoria", "instancia": "1g"},
     "Não há decisão de mérito contra o tomador em primeira instância"),
    ({"sentido": "neutro", "natureza": "extinto_sem_merito", "transito_certificado": True},
     "Não há decisão de mérito contra o tomador"),
    ({"sentido": "favoravel", "natureza": "procedente", "instancia": "1g"},
     "A decisão vigente é favorável ao tomador em primeira instância, ainda sem trânsito em julgado"),
    ({"sentido": "parcial", "natureza": "parcialmente_procedente", "instancia": "2g"},
     "Houve procedência parcial em segunda instância, ainda sem trânsito em julgado"),
    ({"sentido": "parcial", "natureza": "parcialmente_procedente", "transito_certificado": True},
     "Houve procedência parcial, já transitada em julgado"),
    ({"sentido": "parcial", "transito_certificado": True},
     "Houve procedência parcial, já transitada em julgado"),
    ({"sentido": "desfavoravel", "natureza": "improcedente", "instancia": "1g", "recorrida": True},
     "Houve sentença de mérito desfavorável ao tomador em primeira instância, com recurso pendente de julgamento"),
    ({"sentido": "desfavoravel", "natureza": "improcedente", "instancia": "1g"},
     "Houve decisão de mérito desfavorável ao tomador em primeira instância, sem recurso pendente no momento"),
])
def test_template_conta_a_decisao(dv, esperado):
    card = _template_prose(_req(procs=[{"processo_numero": _PN, "decisao_vigente": dv}]))
    assert card["justificativa"] == f"{esperado} (processo {_PN})."


def test_template_sem_processo():
    r = RedacaoRequest(merito_id=1, risco_final="Baixo")
    assert _template_prose(r)["justificativa"] == "Não há decisão de mérito contra o tomador."


# ── Guard helpers ──────────────────────────────────────────────────────────


def test_facts2cell_ordering():
    assert _facts2cell({"sentido": "desfavoravel", "transito_certificado": True}) == "Altissimo"
    assert _facts2cell({"sentido": "favoravel", "natureza": "procedente"}) == "Baixo"
    assert _facts2cell({"natureza": "extinto_sem_merito"}) == "Baixo"
    assert _facts2cell({"sentido": "parcial", "natureza": "parcialmente_procedente"}) == "Medio"
    # natureza=None curto-circuita pra Baixo (sem decisao de merito = baixo),
    # espelhando eval_29.facts2cell verbatim — mesmo com sentido setado.
    assert _facts2cell({"sentido": "parcial"}) == "Baixo"


def test_dominant_picks_worst_band():
    procs = [
        {"processo_numero": "AAA", "decisao_vigente": {"sentido": "favoravel"}},
        {"processo_numero": "BBB", "decisao_vigente": {"sentido": "desfavoravel", "transito_certificado": True}},
    ]
    dv, pn = _dominant_decisao(_req(procs=procs))
    assert pn == "BBB"


def test_ensure_complete_fills_empty_main_fields():
    """LLM deixou campos vazios/None -> template (limpo) preenche; peca_pivo None->''."""
    card = {"justificativa": "", "narrativa_executiva": None, "contribuicao_no_risco": "  ",
            "decisao_justificativa_breve": None, "peca_pivo_motivo": None,
            "proximos_passos_provaveis": []}
    out = _ensure_complete(card, _req(risco="Alto"))
    for f in ("justificativa", "narrativa_executiva", "contribuicao_no_risco",
              "decisao_justificativa_breve"):
        assert out[f] and out[f].strip(), f
        assert lint(out[f]) == []
    assert out["proximos_passos_provaveis"]
    assert out["peca_pivo_motivo"] == ""  # sem peca clara -> string vazia, nunca None


def test_ensure_complete_keeps_nonempty_llm_prose():
    """Nao clobbera prosa boa do LLM."""
    card = {"justificativa": "Texto bom do LLM citando CNJ.",
            "narrativa_executiva": "Resumo. Risco Alto.",
            "contribuicao_no_risco": "Baixa perspectiva de exito.",
            "decisao_justificativa_breve": "Decisao desfavoravel mantida.",
            "peca_pivo_motivo": "A sentenca define o estado.",
            "proximos_passos_provaveis": ["Acompanhar."]}
    out = _ensure_complete(dict(card), _req(risco="Alto"))
    for k, v in card.items():
        assert out[k] == v


def test_corrective_block_echoes_leaks():
    block = _corrective_block([("decimal_score", "0.20"), ("literal_bastidor", "Daycoval")])
    assert "0.20" in block
    assert "Daycoval" in block
    assert "Lista B" in block


_LIMPO = "Em 12/03/2025, o juízo aceitou a apólice e suspendeu a execução."
_COM_NIVEL = "O juízo aceitou a apólice, e por isso o risco é baixo."
_SEM_ACENTO = "Em 12/03/2025, o juizo aceitou a apólice."
_CARD = {"justificativa": _LIMPO, "proximos_passos_provaveis": ["Aguardar a sentença."],
         "narrativa_executiva": "A execucao segue, e o risco é baixo."}  # a tela nao mostra este campo


@pytest.mark.parametrize("respostas, cats, fonte, texto", [
    ([{}], [], "llm", _LIMPO),
    ([{"justificativa": _COM_NIVEL}, {}], ["nivel"], "llm_retry", _LIMPO),
    ([{"proximos_passos_provaveis": ["Acompanhar o risco."]}, {}], ["nivel"], "llm_retry", _LIMPO),
    ([{"narrativa_executiva": "O caso tem 40% de chance."}, {}], ["percentual"], "llm_retry", _LIMPO),
    ([{"justificativa": _COM_NIVEL}] * 2, ["nivel"], "template", "Não há decisão de mérito contra o tomador."),
    # o texto que so perde um acento vale mais que a frase do template
    ([{"justificativa": _SEM_ACENTO}] * 2, ["sem_acento"], "llm_retry", _SEM_ACENTO),
])
def test_o_texto_com_defeito_volta_ao_modelo(monkeypatch, respostas, cats, fonte, texto):
    prompts = []

    class _Provider:
        async def agenerate(self, prompt, **_):
            prompts.append(prompt)
            return SimpleNamespace(text=json.dumps({**_CARD, **respostas[len(prompts) - 1]}),
                                   input_tokens=1, output_tokens=1, metadata={})

    monkeypatch.setattr(redacao, "create_provider", lambda _: _Provider())
    r = asyncio.run(redacao.redact_merito_synthesis(RedacaoRequest(merito_id=1, risco_final="Baixo")))
    assert (r["prose_source"], r["card"]["justificativa"], r["prose_leak_cats"]) == (fonte, texto, cats)
    assert len(prompts) == len(respostas)
    if cats:
        assert prompts[1].startswith(prompts[0]) and "nenhum campo usa a" in prompts[1]
