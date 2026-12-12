"""A justificativa e 1 frase sem data e sem link. Os fatos vao na linha do tempo, e cada um cita o
codigo de um movimento do catalogo: o motor (garantis-shared) poe a data do movimento. A data escrita
pelo modelo saia errada quando o mesmo ato tinha varios movimentos (a conclusao, a decisao, a
publicacao)."""
import asyncio
import json
import re
from types import SimpleNamespace

from src.agents.merito_synthesis import redacao
from src.agents.merito_synthesis.prompts import build_redacao_prompt
from src.agents.merito_synthesis.schemas import RedacaoCard, RedacaoRequest
from src.api.routes.merito_synthesis import redacao_merito_synthesis_endpoint

_MOVS = [
    {"id": "m01", "data": "2026-12-02", "processo_numero": "22842945920268260000",
     "categoria": "decisao_interlocutoria", "resumo": "O relator negou\no efeito suspensivo."},
    {"id": "m02", "data": "2026-11-09", "processo_numero": "10083671120198260008",
     "categoria": "decisao_interlocutoria", "resumo": "O juízo mandou a seguradora depositar."},
]
_DATA = re.compile(r"\d{2}/\d{2}/\d{4}")


def _prompt(movimentos=()):
    return build_redacao_prompt(RedacaoRequest(merito_id=1, risco_final="Medio", movimentos=list(movimentos)))


def test_o_catalogo_entra_com_o_codigo_e_a_data_de_cada_movimento():
    p = _prompt(_MOVS)
    assert ("m01 | 2026-12-02 | 22842945920268260000 | decisao_interlocutoria | "
            "O relator negou o efeito suspensivo.") in p
    assert "m02 | 2026-11-09 | 10083671120198260008 |" in p
    assert p.index("=== CATÁLOGO DE MOVIMENTOS") < p.index("=== O QUE ESCREVER")
    assert "=== CATÁLOGO DE MOVIMENTOS" not in _prompt()


def test_a_justificativa_nao_tem_data_nem_link():
    """O par SIM/NAO ensina melhor que a regra: o SIM sem data e sem link, o NAO com os dois."""
    p = _prompt(_MOVS)
    sim = p.split("SIM:", 1)[1].split("\n", 1)[0]
    nao = p.split("NÃO:", 1)[1].split("\n", 1)[0]
    assert not _DATA.search(sim) and "](" not in sim
    assert _DATA.search(nao) and "](" in nao
    assert "CNJ mascarado" not in p
    assert "Sem data, sem link" in (RedacaoCard.model_fields["justificativa"].description or "")


def test_a_linha_do_tempo_cita_o_codigo_do_movimento_mais_antigo_do_ato():
    p = _prompt(_MOVS)
    for regra in ("Copie só o código", "cite o movimento mais antigo dele",
                  "pendente: true quando o fato é um pedido que nenhum movimento posterior decidiu"):
        assert regra in p, regra


def test_a_linha_do_tempo_atravessa_a_rota(monkeypatch):
    """O motor le a linha do tempo da resposta da rota: o campo que o modelo de resposta perde some."""
    linha = [{"mov": "m01", "fato": "O relator negou o efeito suspensivo ao agravo.", "pendente": False},
             {"mov": "m02", "fato": "O credor pediu o depósito do valor.", "pendente": True}]
    card = {"justificativa": "O juízo mandou a seguradora depositar o valor.", "linha_do_tempo": linha}

    class _Provider:
        async def agenerate(self, prompt, **_):
            return SimpleNamespace(text=json.dumps(card), input_tokens=1, output_tokens=1, metadata={})

    monkeypatch.setattr(redacao, "create_provider", lambda _: _Provider())
    r = asyncio.run(redacao_merito_synthesis_endpoint(
        RedacaoRequest(merito_id=1, risco_final="Alto", movimentos=_MOVS)))
    assert [f.model_dump() for f in r.card.linha_do_tempo] == linha
    assert r.prose_source == "llm"
