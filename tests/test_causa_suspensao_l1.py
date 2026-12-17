"""O motivo da suspensão (`causa_suspensao`) e o efeito do ato na dívida (`efeito_divida`), cada um com o trecho
literal que o ancora.

O L1 escreve o fato, e o código só lê o campo: a suspensão que vem só da garantia sai no L2 (garantis-shared), e
o efeito vai ao `efeito_judicial` do débito (frontend-api, §3.17). Os 4 campos moram no `summary` e nascem vazios.

Run: pytest tests/test_causa_suspensao_l1.py -q
"""
from __future__ import annotations

import re
import typing

import pytest

from src.agents.mov_factsheet.agent import _build_card_v4
from src.agents.mov_factsheet.chunking import reduce_peca_cards
from src.agents.mov_factsheet.prompts_v4 import _REGRAS_CRUS
from src.agents.mov_factsheet.schemas import MovInput
from src.agents.mov_factsheet.schemas_v4 import MovFactSheetCardV4, PeticaoExtractCardV4

CAUSA, EFEITO = "causa_suspensao", "efeito_divida"
CAMPOS = (CAUSA, f"{CAUSA}_trecho", EFEITO, f"{EFEITO}_trecho")
APOLICE = "Em vista da apólice de seguro garantia, defiro a liminar, suspendendo a exigibilidade do crédito"
EMBARGOS = "Recebo os embargos à execução com efeito suspensivo"

#: A ordem do cartão. Sob constrained decoding, a ordem dos campos é a ordem da saída: os antigos saem como antes,
#: e o campo novo entra no FIM. Esta lista só cresce pela ponta.
ORDEM = ("resumo_ato", "tipo_doc", "relevancia_merito", "decisao", "evento_garantia", "valores",
         "data_inferida_ato", "intimacao_pagamento_polo", "intimacao_pagamento_parte", "recorrente_parte",
         "pedido_parte", "pagamento_declarado_polo", "pagamento_declarado_trecho", "ataque_garantia_tipo",
         "ataque_garantia_polo", "ataque_garantia_trecho", *CAMPOS)


def test_a_ordem_do_cartao_so_cresce_pela_ponta():
    assert tuple(MovFactSheetCardV4.model_fields)[:len(ORDEM)] == ORDEM


class TestOSchema:
    def test_os_4_campos_nascem_vazios(self):
        """Default diferente de None faria todo cartão afirmar um motivo por omissão."""
        for cls in (MovFactSheetCardV4, PeticaoExtractCardV4):
            assert all(cls.model_fields[c].default is None for c in CAMPOS), cls
        valores = lambda c: set(typing.get_args(typing.get_args(MovFactSheetCardV4.model_fields[c].annotation)[0]))  # noqa: E731
        assert valores(CAUSA) == {"garantia_aceita", "deposito", "liminar", "parcelamento_transacao",
                                  "irdr_tema_repetitivo", "causa_prejudicial"}
        assert valores(EFEITO) == {"cancela", "suspende", "nenhum"}

    @pytest.mark.parametrize("campo, termos", [
        (CAUSA, ("garantia_aceita", "fórmula", "presentes os requisitos", "outro motivo", "garantido o juízo", "null")),
        (EFEITO, ("exigibilidade", "embargos", "efeito suspensivo", "parte", "null"))])
    def test_o_prompt_e_o_schema_trazem_a_mesma_regra(self, campo, termos):
        regra = _REGRAS_CRUS[_REGRAS_CRUS.index(f"- {campo}:"):]
        for texto in (regra, MovFactSheetCardV4.model_fields[campo].description):
            for termo in termos:
                assert termo in " ".join(texto.split()).lower(), termo

    def test_a_descricao_nao_traz_numero_de_caso_real(self):
        """A descrição vai no `response_schema` de toda chamada: o número de um caso real seria copiado."""
        for campo in CAMPOS:
            assert not re.search(r"\d[\d.\-/]{6,}", MovFactSheetCardV4.model_fields[campo].description), campo


def _decisao(**campos) -> dict:
    return {"resumo_ato": "O juízo deferiu a liminar.", "tipo_doc": "decisao_interlocutoria",
            "relevancia_merito": "alta",
            "decisao": {"tem_decisao": True, "natureza": "interlocutoria", "dispositivo": APOLICE},
            CAUSA: "garantia_aceita", f"{CAUSA}_trecho": APOLICE, EFEITO: "suspende", f"{EFEITO}_trecho": APOLICE,
            **campos}


def _card(parsed: dict | None = None, texto: str | None = APOLICE, **kw) -> tuple:
    card = _build_card_v4(parsed or _decisao(), MovInput(mov_id="m", texto=texto or ""), texto=texto, **kw)
    return card[CAUSA], card[EFEITO]


class TestAAncora:
    def test_o_ato_que_decide_guarda_o_motivo_e_o_efeito(self):
        assert _card() == ("garantia_aceita", "suspende")

    def test_a_leitura_da_imagem_nao_confere_o_trecho(self):
        """Sem o texto (a leitura da imagem), não há onde conferir: vale o trecho."""
        assert _card(texto=None) == ("garantia_aceita", "suspende")

    @pytest.mark.parametrize("kw", [
        {"parsed": _decisao(decisao={"tem_decisao": False})},
        {"sem_corpo": True},
        {"classe": "peticao", "card_cls": PeticaoExtractCardV4}], ids=["sem_decisao", "sem_corpo", "peticao"])
    def test_fora_do_ato_que_decide_os_2_campos_saem_vazios(self, kw):
        assert _card(**kw) == (None, None)

    def test_o_trecho_que_o_texto_nao_traz_nao_ancora(self):
        assert _card(texto="Vistos. Intime-se a executada para pagar o débito em 5 dias.") == (None, None)

    @pytest.mark.parametrize("trecho", [None, "", "-", "null", "a apólice"])
    def test_sem_o_trecho_o_campo_sai_vazio(self, trecho):
        assert _card(_decisao(**{f"{CAUSA}_trecho": trecho})) == (None, "suspende")

    def test_suspende_sem_a_palavra_da_divida_sai_vazio(self):
        """Os embargos com efeito suspensivo param o processo, e não a dívida."""
        texto = f"{APOLICE}. {EMBARGOS}"
        assert _card(_decisao(**{f"{EFEITO}_trecho": EMBARGOS}), texto=texto) == ("garantia_aceita", None)
        assert _card(_decisao(**{EFEITO: "nenhum", f"{EFEITO}_trecho": EMBARGOS}), texto=texto)[1] == "nenhum"


class TestAPecaChunkada:
    @staticmethod
    def _cards(n: int) -> list[dict]:
        return [{"mov_id": "m", "resumo_ato": f"parte {i}", "tipo_doc": "sentenca", "relevancia_merito": "alta",
                 "decisao": {}, "evento_garantia": {"tipo": "nenhum"}, "valores": {}} for i in range(n)]

    def test_o_reduce_leva_o_par_do_pedaco_que_decide(self):
        cards = self._cards(2)
        cards[0].update({CAUSA: "liminar", f"{CAUSA}_trecho": "outro trecho"})
        cards[1].update({"decisao": {"tem_decisao": True, "natureza": "procedente"},
                         CAUSA: "garantia_aceita", f"{CAUSA}_trecho": APOLICE})
        out = reduce_peca_cards(cards)
        assert (out[CAUSA], out[f"{CAUSA}_trecho"], out[EFEITO]) == ("garantia_aceita", APOLICE, None)

    def test_sem_o_campo_no_pedaco_que_decide_vale_o_1o_pedaco_que_o_traz(self):
        cards = self._cards(3)
        cards[1].update({EFEITO: "cancela", f"{EFEITO}_trecho": "declaro nula a CDA"})
        cards[2]["decisao"] = {"tem_decisao": True, "natureza": "procedente"}
        out = reduce_peca_cards(cards)
        assert (out[EFEITO], out[f"{EFEITO}_trecho"], out[CAUSA]) == ("cancela", "declaro nula a CDA", None)


def test_o_prompt_do_L2_e_BYTE_IDENTICO_com_e_sem_os_4_campos():
    """O L2 monta o prompt chave a chave: quem lê o motivo é o código do garantis-shared, e não o modelo do L2."""
    from src.agents.processo_synthesis.prompts import _summarize_factsheet
    from src.agents.processo_synthesis.schemas import MovFactSheetMin

    base = {"mov_id": "m1", "data": "2026-11-20", "origem": "mov", "tipo_doc": "decisao_interlocutoria",
            "resumo_ato": "O juízo deferiu a liminar.", "decisao": {"tem_decisao": True},
            "evento_garantia": {"tipo": "nenhum"}}
    com = _summarize_factsheet(MovFactSheetMin(**base, **{c: "x" for c in CAMPOS}))
    assert com == _summarize_factsheet(MovFactSheetMin(**base))
