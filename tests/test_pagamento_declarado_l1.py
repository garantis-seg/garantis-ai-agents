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

    def test_os_2_campos_vem_depois_dos_antigos(self):
        """Sob constrained decoding a ordem dos campos é a ordem da saída: no fim, os campos antigos
        saem como antes. Depois deles, só os 3 do pedido contra a garantia."""
        assert list(MovFactSheetCardV4.model_fields)[-5:-3] == [POLO, TRECHO]

    def test_a_descricao_tira_o_ato_do_juizo_o_parcelamento_as_custas_e_a_garantia(self):
        """Cada termo é uma peça que fala de pagamento sem que a dívida esteja paga. A quitação de 1 CDA só vale
        com o número dela: sem ele, o consumidor leria a execução inteira."""
        desc = MovFactSheetCardV4.model_fields[POLO].description
        for termo in ("PARTE", "924, II", "juízo", "petição inicial", "PARCELAMENTO", "PARTE do valor",
                      "não traz o número dela", "custas", "GARANTIA", "satisfação do crédito", "null"):
            assert termo in desc, termo

    def test_a_descricao_do_trecho_nao_traz_exemplo_de_caso_real(self):
        """A descrição vai no `response_schema` de toda chamada: o número de um caso real seria copiado."""
        import re
        for campo in (POLO, TRECHO):
            assert not re.search(r"\d[\d.\-/]{6,}", MovFactSheetCardV4.model_fields[campo].description), campo

    def test_o_prompt_repete_a_regra_dos_2_campos(self):
        regra = _REGRAS_CRUS[_REGRAS_CRUS.index(f"- {POLO}:"):]
        for termo in (f"- {TRECHO}:", "juízo", "petição inicial", "PARCELAMENTO", "só 1 das CDAs",
                      "TRECHO LITERAL", "número da CDA"):
            assert termo in regra, termo


def _parsed(**campos) -> dict:
    return {"resumo_ato": "A Fazenda informa a liquidação da CDA e requer a extinção.", "tipo_doc": "peticao",
            "relevancia_merito": "alta", **campos}


def _card(classe="1B", card_cls=None, sem_corpo=False, **campos) -> dict:
    """O card de uma unidade real: o shared manda sempre a classe (`_classe_da_unidade`)."""
    from src.agents.mov_factsheet.agent import _build_card_v4
    from src.agents.mov_factsheet.schemas import MovInput

    parsed = _parsed(**{POLO: "ativo", TRECHO: CARREFOUR, **campos})
    card = _build_card_v4(parsed, MovInput(mov_id="m", texto="x"), card_cls=card_cls, sem_corpo=sem_corpo,
                          classe=classe)
    return card[POLO], card[TRECHO]


class TestAAncora:
    def test_o_card_guarda_o_polo_e_o_trecho_da_peca(self):
        """⛔ MUTANTE: a trava pela classe zera todo movimento (`bool(classe)`)."""
        assert _card() == ("ativo", CARREFOUR)

    def test_o_documento_incerto_da_parte_guarda_e_o_da_inicial_nao(self):
        """O 1X pode ser a petição da parte ou a inicial: quem decide é o `tipo_doc`. ⛔ MUTANTE: a trava pela
        classe pega o `doc_incerto`."""
        assert _card(classe="doc_incerto", card_cls=PeticaoExtractCardV4) == ("ativo", CARREFOUR)
        assert _card(classe="doc_incerto", card_cls=PeticaoExtractCardV4, tipo_doc="peticao_inicial") == (None,
                                                                                                         None)

    @pytest.mark.parametrize("tipo_doc", ["peticao_inicial", "sentenca", "acordao", "decisao_interlocutoria",
                                          "despacho", "citacao", "mandado"])
    def test_a_inicial_e_o_ato_do_juizo_nao_declaram_o_pagamento(self, tipo_doc):
        """A inicial da EF vem do credor e manda pagar. O ato do juízo põe o desfecho em `decisao`. A trava não
        depende do prompt."""
        assert _card(tipo_doc=tipo_doc) == (None, None)

    @pytest.mark.parametrize("trecho", [None, "", "   ", "-", "null", "a exequente junta a procuração"])
    def test_sem_o_trecho_com_a_palavra_o_card_nao_afirma_o_pagamento(self, trecho):
        """O trecho é a âncora, como o `dispositivo` da decisão: sem ele, ou sem a palavra de pagamento nele,
        ninguém confere o pagamento."""
        assert _card(**{TRECHO: trecho}) == (None, None)

    def test_sem_o_polo_o_trecho_tambem_sai(self):
        assert _card(**{POLO: None}) == (None, None)

    def test_sem_corpo_e_na_peticao_inicial_os_2_campos_saem_vazios(self):
        """Sem corpo não há trecho. A petição inicial é o pedido da ação, e não a notícia de um pagamento."""
        assert _card(sem_corpo=True) == (None, None)
        assert _card(classe="peticao", card_cls=PeticaoExtractCardV4) == (None, None)

    @pytest.mark.parametrize("classe, texto, esperado", [
        ("peticao", "Juntada de petição da exequente. " * 20, (None, None)),
        ("1B", "Juntada", (None, None)),
        ("1B", "Juntada de petição da exequente. " * 20, ("ativo", CARREFOUR))],
        ids=["inicial", "sem_corpo", "peticao_da_parte"])
    def test_o_classify_passa_a_classe_e_o_corpo_a_trava(self, monkeypatch, classe, texto, esperado):
        """A ligação do `classify_mov_factsheet` com a trava: a classe da unidade e o `sem_corpo` chegam ao
        `_build_card_v4`. ⛔ MUTANTES: a chamada perde o `classe=classe`; o `_sem_corpo(...)` vira False."""
        import asyncio
        import json
        from types import SimpleNamespace

        import src.agents.mov_factsheet.agent as l1

        async def _chamada(provider, **kw):
            return SimpleNamespace(text=json.dumps(_parsed(**{POLO: "ativo", TRECHO: CARREFOUR})), input_tokens=1,
                                   output_tokens=1, cached_tokens=0, metadata={"model_variant": "text"})

        monkeypatch.setattr(l1, "call_l1_with_vision_fallback", _chamada)
        monkeypatch.setattr(l1, "create_provider", lambda p: object())
        mov = {"mov_id": "m-1", "data": "2026-11-20", "texto": texto}
        out = asyncio.run(l1.classify_mov_factsheet(processo={"cnj": "0", "familia": "fiscal"}, mov=mov,
                                                    classe=classe))
        assert "error" not in out["card"]
        assert (out["card"][POLO], out["card"][TRECHO]) == esperado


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
