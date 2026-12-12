"""L2 PROSA — passe de redacao. Testa as partes DETERMINISTICAS (sem LLM):
o prompt (so fatos, sem o nivel e sem blocos de decisao) e o guard.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.agents.merito_synthesis import redacao
from src.agents.merito_synthesis.prompts import (
    _FILTRO_SEM_NIVEL,
    _build_filtro_redacao,
    build_redacao_prompt,
)
from src.agents.merito_synthesis.redacao import _corrective_block
from src.agents.merito_synthesis.schemas import RedacaoRequest
from src.api.routes.merito_synthesis import redacao_merito_synthesis_endpoint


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
     "  o juízo mandou acionar a garantia | processo 0001234-56.2020.8.26.0100"),
    ({"garantia_acionada_tier": "seguradora_paga"},
     "  a seguradora pagou ou se dispôs a pagar | processo 0001234-56.2020.8.26.0100"),
    ({"garantia_data_atual": "2022-07-20", "garantia_status_atual": "aceito"}, None),
    (None, None),
])
def test_o_acionamento_da_garantia_entra_no_prompt(dv, linha):
    """O bloco nao traz a data do L2: a data do fato sai do movimento do catalogo."""
    p = build_redacao_prompt(_req(procs=[{"processo_numero": "0001234-56.2020.8.26.0100", "decisao_vigente": dv}]))
    assert ("=== A GARANTIA FOI ACIONADA" in p) == bool(linha)
    assert linha is None or linha in p
    assert "2022-07-20 |" not in p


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


# ── Guard helpers ──────────────────────────────────────────────────────────


def test_corrective_block_echoes_leaks():
    block = _corrective_block([("decimal_score", "0.20"), ("literal_bastidor", "Daycoval")])
    assert "0.20" in block
    assert "Daycoval" in block
    assert "Lista B" in block


_LIMPO = "O juízo aceitou a apólice e suspendeu a execução."
_COM_NIVEL = "O juízo aceitou a apólice, e por isso o risco é baixo."
_SEM_ACENTO = "O juizo aceitou a apólice."
_COM_DATA = "Em 12/03/2025, o juízo aceitou a apólice."
_FATO_COM_DATA = [{"mov": "m01", "fato": "Em 09/11/2026, o juízo mandou a seguradora depositar."}]
_CARD = {"justificativa": _LIMPO, "proximos_passos_provaveis": ["Aguardar a sentença."],
         "narrativa_executiva": "A execucao segue, e o risco é baixo."}  # a tela nao mostra este campo


def _roda(monkeypatch, respostas):
    """A rota com o modelo falso: cada chamada devolve a resposta seguinte da lista."""
    prompts = []

    class _Provider:
        async def agenerate(self, prompt, **_):
            prompts.append(prompt)
            r = respostas[len(prompts) - 1]
            if isinstance(r, Exception):
                raise r
            return SimpleNamespace(text=r if isinstance(r, str) else json.dumps({**_CARD, **r}),
                                   input_tokens=1, output_tokens=1, metadata={"cost_usd": 1})

    monkeypatch.setattr(redacao, "create_provider", lambda _: _Provider())
    return redacao_merito_synthesis_endpoint(RedacaoRequest(merito_id=1, risco_final="Baixo")), prompts


_FATO_BOM = {"mov": "m02", "fato": "O relator negou a suspensão.", "pendente": False}
_FATO_RECUSADO = {"mov": "m01", "fato": "O juízo aplicou multa de 20%.", "pendente": False}


@pytest.mark.parametrize("retry, fonte", [
    ({"linha_do_tempo": [_FATO_RECUSADO, _FATO_BOM]}, "llm_retry"),
    ("nao e json", "llm"),
    (TimeoutError(), "llm"),
])
def test_o_fato_que_a_tela_recusa_sai_e_o_resto_do_card_fica(monkeypatch, retry, fonte):
    """O fato recusado nas 2 tentativas sai da linha do tempo. A justificativa e os outros fatos vao a tela."""
    chama, _ = _roda(monkeypatch, [{"linha_do_tempo": [_FATO_RECUSADO, _FATO_BOM]}, retry])
    r = asyncio.run(chama)
    assert (r.prose_source, r.card.justificativa, r.prose_leak_cats) == (fonte, _LIMPO, ["percentual"])
    assert [f.fato for f in r.card.linha_do_tempo] == [_FATO_BOM["fato"]]


@pytest.mark.parametrize("respostas, cats, fonte, texto", [
    ([{}], [], "llm", _LIMPO),
    ([{"justificativa": _COM_NIVEL}, {}], ["nivel"], "llm_retry", _LIMPO),
    ([{"proximos_passos_provaveis": ["Acompanhar o risco."]}, {}], ["nivel"], "llm_retry", _LIMPO),
    ([{"narrativa_executiva": "O caso tem 40% de chance."}, {}], ["percentual"], "llm_retry", _LIMPO),
    # o texto que so perde um acento vale mais que nenhum: serve o do retry e, sem ele, o 1o
    ([{"justificativa": _SEM_ACENTO}, {}], ["sem_acento"], "llm_retry", _LIMPO),
    ([{"justificativa": _COM_NIVEL}, {"justificativa": _SEM_ACENTO}], ["nivel"], "llm_retry", _SEM_ACENTO),
    ([{"justificativa": _SEM_ACENTO}, {"justificativa": _COM_NIVEL}], ["sem_acento"], "llm", _SEM_ACENTO),
    ([{"justificativa": _SEM_ACENTO}, "nao e json"], ["sem_acento"], "llm", _SEM_ACENTO),
    ([{"justificativa": _SEM_ACENTO}, {"justificativa": " "}], ["sem_acento"], "llm", _SEM_ACENTO),
    ([{"justificativa": _SEM_ACENTO}, TimeoutError()], ["sem_acento"], "llm", _SEM_ACENTO),
    # a data escrita pelo modelo volta a ele, e a que fica serve: a linha do tempo traz a data certa
    ([{"justificativa": _COM_DATA}, {}], ["data"], "llm_retry", _LIMPO),
    ([{"linha_do_tempo": _FATO_COM_DATA}, {}], ["data"], "llm_retry", _LIMPO),
    ([{"justificativa": _COM_DATA}] * 2, ["data"], "llm_retry", _COM_DATA),
    ([{"justificativa": "Em 1º de Abril, o juízo aceitou a apólice."}, {}], ["data"], "llm_retry", _LIMPO),
    ([{"justificativa": "Em março de 2025, o juízo aceitou a apólice."}, {}], ["data"], "llm_retry", _LIMPO),
    # a resposta que nem e JSON e a que nao traz a justificativa tambem voltam ao modelo
    (["nao e json", {}], ["sem_texto"], "llm_retry", _LIMPO),
    ([{"justificativa": None}, {}], ["sem_texto"], "llm_retry", _LIMPO),
    # sem texto que sirva, a justificativa volta vazia: e o que o motor le como falha do passe
    ([{"justificativa": _COM_NIVEL}] * 2, ["nivel"], "sem_texto", ""),
    (["nao e json"] * 2, ["sem_texto"], "sem_texto", ""),
    # o retry que cai na rede, sem 1o texto que sirva, sobe: o cliente do motor tenta de novo
    ([{"justificativa": _COM_NIVEL}, TimeoutError()], None, None, None),
])
def test_o_texto_com_defeito_volta_ao_modelo(monkeypatch, respostas, cats, fonte, texto):
    chama, prompts = _roda(monkeypatch, respostas)
    if fonte is None:
        with pytest.raises(HTTPException) as erro:
            asyncio.run(chama)
        assert erro.value.status_code == 500 and len(prompts) == len(respostas)
        return
    r = asyncio.run(chama)
    assert (r.prose_source, r.card.justificativa, r.prose_leak_cats) == (fonte, texto, cats)
    assert len(prompts) == len(respostas)
    assert r.usage["cost_usd"] == sum(not isinstance(x, Exception) for x in respostas)
    if texto:
        assert texto in r.raw_response or json.dumps(texto) in r.raw_response
    if cats:
        assert prompts[1].startswith(prompts[0]) and "nenhum campo usa a" in prompts[1]
