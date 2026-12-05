"""O pagamento que uma PARTE declara na peça — `pagamento_declarado_polo` e `pagamento_declarado_trecho`.

O `efeito_judicial` (§3.17) não tinha estado para o débito pago. No conexo 1486399 (Carrefour), a Fazenda
de SP juntou um pedido de extinção que diz que a CDA está "Liquidada", e a leitura não tinha onde pôr isso.
O L1 diz o POLO de quem declara e copia o trecho. Quem decide se a palavra é a do credor da execução
fiscal é o frontend-api, que lê os 2 campos do `summary` do card. Card 1amdve2gj02.

Run: pytest tests/test_pagamento_declarado_l1.py -q
"""
from __future__ import annotations

import typing

import pytest

from src.agents.mov_factsheet.chunking import reduce_peca_cards
from src.agents.mov_factsheet.prompts_v4 import _REGRAS_CRUS
from src.agents.mov_factsheet.schemas_v4 import MovFactSheetCardV4, PeticaoExtractCardV4

POLO = "pagamento_declarado_polo"
TRECHO = "pagamento_declarado_trecho"
CARREFOUR = "a CDA nº 1.319.582.650 encontra-se Liquidada, razão pela qual requer a extinção do feito"


class TestOSchema:
    def test_os_2_campos_nascem_vazios_e_o_polo_e_neutro(self):
        """Default diferente de None faria todo card AFIRMAR um pagamento por omissão."""
        polo, trecho = MovFactSheetCardV4.model_fields[POLO], MovFactSheetCardV4.model_fields[TRECHO]
        assert polo.default is None and trecho.default is None
        assert set(typing.get_args(typing.get_args(polo.annotation)[0])) == {"ativo", "passivo"}
        assert typing.get_args(trecho.annotation) == (str, type(None))

    def test_os_2_campos_sao_os_ultimos_do_card(self):
        """Sob constrained decoding a ordem dos campos é a ordem da saída: no fim, os campos antigos
        saem como antes."""
        assert list(MovFactSheetCardV4.model_fields)[-2:] == [POLO, TRECHO]

    def test_a_descricao_tira_o_ato_do_juizo_o_parcelamento_as_custas_e_a_garantia(self):
        """Cada termo é uma peça que fala de pagamento sem que a dívida esteja paga."""
        desc = MovFactSheetCardV4.model_fields[POLO].description
        for termo in ("PARTE", "924, II", "juízo", "PARCELAMENTO", "PARTE do valor", "custas", "GARANTIA",
                      "satisfação do crédito", "null"):
            assert termo in desc, termo

    def test_o_prompt_repete_a_regra_dos_2_campos(self):
        assert f"- {POLO}:" in _REGRAS_CRUS and f"- {TRECHO}:" in _REGRAS_CRUS


def _parsed(**campos) -> dict:
    return {"resumo_ato": "A Fazenda informa a liquidação da CDA e requer a extinção.", "tipo_doc": "peticao",
            "relevancia_merito": "alta", **campos}


class TestAAncora:
    def test_o_card_guarda_o_polo_e_o_trecho_da_peca(self):
        from src.agents.mov_factsheet.agent import _build_card_v4
        from src.agents.mov_factsheet.schemas import MovInput

        card = _build_card_v4(_parsed(**{POLO: "ativo", TRECHO: CARREFOUR}), MovInput(mov_id="m", texto="x"))
        assert (card[POLO], card[TRECHO]) == ("ativo", CARREFOUR)

    @pytest.mark.parametrize("trecho", [None, "", "   "])
    def test_sem_o_trecho_o_card_nao_afirma_o_pagamento(self, trecho):
        """O trecho é a âncora, como o `dispositivo` da decisão: sem ele, ninguém confere o pagamento."""
        from src.agents.mov_factsheet.agent import _build_card_v4
        from src.agents.mov_factsheet.schemas import MovInput

        card = _build_card_v4(_parsed(**{POLO: "ativo", TRECHO: trecho}), MovInput(mov_id="m", texto="x"))
        assert (card[POLO], card[TRECHO]) == (None, None)

    def test_sem_corpo_e_na_peticao_inicial_os_2_campos_saem_vazios(self):
        """Sem corpo não há trecho. A petição inicial é o pedido da ação, e não a notícia de um pagamento."""
        from src.agents.mov_factsheet.agent import _build_card_v4
        from src.agents.mov_factsheet.schemas import MovInput

        mov = MovInput(mov_id="m", texto="x")
        parsed = _parsed(**{POLO: "ativo", TRECHO: CARREFOUR})
        assert _build_card_v4(parsed, mov, sem_corpo=True)[POLO] is None
        inicial = {**parsed, "tipo_doc": "peticao_inicial"}
        assert _build_card_v4(inicial, mov, card_cls=PeticaoExtractCardV4, classe="peticao")[POLO] is None


class TestAPecaChunkada:
    @pytest.mark.parametrize("posicao", [0, 1, 2])
    def test_o_reduce_guarda_o_polo_e_o_trecho_do_mesmo_pedaco(self, posicao):
        """Fora do reduce, a peça grande perderia os 2 campos em silêncio. O trecho vem do pedaço do polo."""
        cards = [{"mov_id": "m", "resumo_ato": f"parte {i}", "tipo_doc": "peticao", "relevancia_merito": "alta",
                  "decisao": {}, "evento_garantia": {"tipo": "nenhum"}, "valores": {}, TRECHO: f"outro {i}"}
                 for i in range(3)]
        cards[posicao].update({POLO: "ativo", TRECHO: CARREFOUR})
        out = reduce_peca_cards(cards)
        assert (out[POLO], out[TRECHO]) == ("ativo", CARREFOUR)

    def test_sem_o_polo_em_pedaco_nenhum_o_reduce_da_None(self):
        cards = [{"mov_id": "m", "resumo_ato": "x", "tipo_doc": "peticao", "decisao": {},
                  "evento_garantia": {"tipo": "nenhum"}, "valores": {}}]
        out = reduce_peca_cards(cards)
        assert (out[POLO], out[TRECHO]) == (None, None)


class TestOL2NaoMuda:
    def test_o_prompt_do_L2_e_BYTE_IDENTICO_com_e_sem_os_2_campos(self):
        """Os 2 campos servem o `efeito_judicial`, e não o risco: o L2 monta o prompt chave a chave, e as
        chaves novas não entram nele."""
        from src.agents.processo_synthesis.prompts import _summarize_factsheet
        from src.agents.processo_synthesis.schemas import MovFactSheetMin

        base = {"mov_id": "m1", "data": "2026-11-20", "origem": "mov", "tipo_doc": "peticao",
                "resumo_ato": "A Fazenda requer a extinção pelo pagamento.",
                "decisao": {"tem_decisao": False}, "evento_garantia": {"tipo": "nenhum"}}
        sem = _summarize_factsheet(MovFactSheetMin(**base))
        com = _summarize_factsheet(MovFactSheetMin(**base, **{POLO: "ativo", TRECHO: CARREFOUR}))
        assert com == sem
