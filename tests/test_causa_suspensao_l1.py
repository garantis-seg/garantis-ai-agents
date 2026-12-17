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
from garantis_shared.engine_v6.layer2_processo_synthesis.garantia_doctext_classifier import CAUSA_DA_GARANTIA

from src.agents.mov_factsheet.agent import _build_card_v4, _reduce_peca_and_rederive
from src.agents.mov_factsheet.chunking import reduce_peca_cards
from src.agents.mov_factsheet.prompts_v4 import _REGRAS_CRUS
from src.agents.mov_factsheet.schemas import MovInput
from src.agents.mov_factsheet.schemas_v4 import MovFactSheetCardV4, PeticaoExtractCardV4

CAUSA, EFEITO = "causa_suspensao", "efeito_divida"
CAMPOS = (CAUSA, f"{CAUSA}_trecho", EFEITO, f"{EFEITO}_trecho")
APOLICE = "Em vista da apólice de seguro garantia, defiro a liminar, suspendendo a exigibilidade do crédito"
EMBARGOS = "Recebo os embargos à execução com efeito suspensivo"
NULIDADE = "Julgo procedente o pedido e declaro nula a CDA objeto da execução"

#: A ordem do cartão. Sob constrained decoding, a ordem dos campos é a ordem da saída: os antigos saem como antes,
#: e o campo novo entra no FIM. Esta lista só cresce pela ponta.
ORDEM = ("resumo_ato", "tipo_doc", "relevancia_merito", "decisao", "evento_garantia", "valores",
         "data_inferida_ato", "intimacao_pagamento_polo", "intimacao_pagamento_parte", "recorrente_parte",
         "pedido_parte", "pagamento_declarado_polo", "pagamento_declarado_trecho", "ataque_garantia_tipo",
         "ataque_garantia_polo", "ataque_garantia_trecho", *CAMPOS)


def test_a_ordem_do_cartao_so_cresce_pela_ponta():
    assert tuple(MovFactSheetCardV4.model_fields)[:len(ORDEM)] == ORDEM


def _valores(campo):
    return set(typing.get_args(typing.get_args(MovFactSheetCardV4.model_fields[campo].annotation)[0]))


class TestOSchema:
    def test_os_4_campos_nascem_vazios(self):
        """Default diferente de None faria todo cartão afirmar um motivo por omissão."""
        for cls in (MovFactSheetCardV4, PeticaoExtractCardV4):
            assert all(cls.model_fields[c].default is None for c in CAMPOS), cls
        assert _valores(CAUSA) == {"garantia_aceita", "deposito", "liminar", "parcelamento_transacao",
                                   "irdr_tema_repetitivo", "causa_prejudicial"}, (
            "causa nova: decida no garantis-shared (tira_suspensao_da_garantia) se ela tira a suspensão")
        assert _valores(EFEITO) == {"cancela", "suspende", "nenhum"}

    def test_a_causa_que_o_l2_le_e_um_valor_do_l1(self):
        """O L2 tira a suspensão do cartão com esta causa. Com o valor renomeado só de um lado, a regra fica muda e a
        suspensão que vem só da garantia volta a segurar a faixa."""
        assert CAUSA_DA_GARANTIA in _valores(CAUSA)

    @pytest.mark.parametrize("campo, termos", [
        (CAUSA, ("garantia_aceita", "fórmula", "presentes os requisitos", "outro motivo", "garantido o juízo", "null")),
        (EFEITO, ("exigibilidade", "embargos", "efeito suspensivo", "parte", "penhora", "protesto",
                  "garantia ou do depósito", "null"))])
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
        """O rótulo e o trecho caem juntos: o trecho inventado não fica no card."""
        texto = "Vistos. Intime-se a executada para pagar o débito em 5 dias."
        card = _build_card_v4(_decisao(), MovInput(mov_id="m", texto=texto), texto=texto)
        assert [card[c] for c in CAMPOS] == [None] * 4

    def test_o_ato_que_cancela_guarda_o_cancelamento(self):
        """A palavra da suspensão vale só para 'suspende': o cancelamento não diz "exigibilidade"."""
        parsed = _decisao(**{EFEITO: "cancela", f"{EFEITO}_trecho": NULIDADE})
        assert _card(parsed, texto=f"{APOLICE}. {NULIDADE}") == ("garantia_aceita", "cancela")

    def test_a_garantia_aceita_sem_a_garantia_no_trecho_sai_vazia(self):
        """Com 'garantia_aceita', o L2 apaga a suspensão: o trecho tem de citar a garantia."""
        formula = "Presentes os requisitos, defiro a liminar para suspender a exigibilidade do crédito"
        assert _card(_decisao(**{f"{CAUSA}_trecho": formula}), texto=f"{APOLICE}. {formula}") == (None, "suspende")

    @pytest.mark.parametrize("tipo_doc", ["recurso", "embargos", "peticao"])
    def test_na_peca_de_parte_os_2_campos_saem_vazios(self, tipo_doc):
        """A parte pede o efeito, e o juízo o dá: a decisão que a peça transcreve não é dela."""
        assert _card(_decisao(tipo_doc=tipo_doc)) == (None, None)

    @pytest.mark.parametrize("trecho", [None, "", "-", "null", "a apólice"])
    def test_sem_o_trecho_o_campo_sai_vazio(self, trecho):
        assert _card(_decisao(**{f"{CAUSA}_trecho": trecho})) == (None, "suspende")

    def test_suspende_sem_a_palavra_da_divida_sai_vazio(self):
        """Os embargos com efeito suspensivo param o processo, e não a dívida."""
        texto = f"{APOLICE}. {EMBARGOS}"
        assert _card(_decisao(**{f"{EFEITO}_trecho": EMBARGOS}), texto=texto) == ("garantia_aceita", None)
        # 'nenhum' vem sem trecho (o schema manda null), e sai vazio: o leitor lê os 2 como "sem efeito".
        assert _card(_decisao(**{EFEITO: "nenhum", f"{EFEITO}_trecho": None}), texto=texto)[1] is None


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

    def test_o_par_de_outro_pedaco_nao_entra(self):
        """O par de outro pedaço pode ser o da sentença que o acórdão cita no relatório."""
        cards = self._cards(3)
        cards[1].update({EFEITO: "cancela", f"{EFEITO}_trecho": "declaro nula a CDA"})
        cards[2]["decisao"] = {"tem_decisao": True, "natureza": "improcedente"}
        out = reduce_peca_cards(cards)
        assert [out[c] for c in CAMPOS] == [None] * 4

    def test_na_peca_de_parte_o_par_do_pedaco_transcrito_sai(self):
        """O recurso transcreve a sentença num pedaço: o rótulo da peça vale, e o par cai."""
        cards = self._cards(2)
        cards[0]["tipo_doc"] = "recurso"
        cards[1].update({"decisao": {"tem_decisao": True, "natureza": "procedente"},
                         EFEITO: "cancela", f"{EFEITO}_trecho": NULIDADE})
        out = _reduce_peca_and_rederive(cards)
        assert out["tipo_doc"] == "recurso" and [out[c] for c in CAMPOS] == [None] * 4


def test_o_prompt_do_L2_e_BYTE_IDENTICO_com_e_sem_os_4_campos():
    """O L2 monta o prompt chave a chave: quem lê o motivo é o código do garantis-shared, e não o modelo do L2."""
    from src.agents.processo_synthesis.prompts import _summarize_factsheet
    from src.agents.processo_synthesis.schemas import MovFactSheetMin

    base = {"mov_id": "m1", "data": "2026-11-20", "origem": "mov", "tipo_doc": "decisao_interlocutoria",
            "resumo_ato": "O juízo deferiu a liminar.", "decisao": {"tem_decisao": True},
            "evento_garantia": {"tipo": "nenhum"}}
    com = _summarize_factsheet(MovFactSheetMin(**base, **{c: "x" for c in CAMPOS}))
    assert com == _summarize_factsheet(MovFactSheetMin(**base))
