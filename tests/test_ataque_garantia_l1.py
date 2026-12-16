"""O pedido da PARTE contra a garantia (`ataque_garantia_tipo`, `_polo` e `_trecho`), fora do campo do ato do juízo.

A leitura tinha 1 campo só para os 2. A impugnação da credora saía como "Garantia recusada pelo juízo", e o pedido do
sinistro no fim de uma petição não saía em lugar nenhum. A parte pede, e o juízo decide: na peça de parte, o
`evento_garantia` fica só com a oferta, e quem garante isso é o código.

Run: pytest tests/test_ataque_garantia_l1.py -q
"""
from __future__ import annotations

import asyncio
import json
import typing
from functools import partial
from types import SimpleNamespace

import pytest
from garantis_shared.engine_v6.layer1_policy_factsheet.gatekeeper_contract import GATEKEEPER_GARANTIA_TIPOS
from garantis_shared.engine_v6.layer2_processo_synthesis.garantia_doctext_classifier import classify_garantia_doctext

import src.agents.mov_factsheet.agent as l1
from src.agents.mov_factsheet.agent import _build_card_v4, _reduce_peca_and_rederive
from src.agents.mov_factsheet.chunking import CHUNK_SIZE
from src.agents.mov_factsheet.prompts_v4 import _REGRAS_CRUS
from src.agents.mov_factsheet.schemas import MovInput
from src.agents.mov_factsheet.schemas_v4 import EventoGarantiaV4, MovFactSheetCardV4, PeticaoExtractCardV4

TIPO, POLO, TRECHO = CAMPOS = ("ataque_garantia_tipo", "ataque_garantia_polo", "ataque_garantia_trecho")
SINISTRO = "requer, sucessivamente, que a seguradora seja chamada a cumprir a apólice"
PEDIDO = {TIPO: "acionar", POLO: "ativo", TRECHO: SINISTRO}
VAZIO = dict.fromkeys(CAMPOS)


def _le(monkeypatch, corpo: str, resposta, variante: str = "text") -> dict:
    """A leitura de ponta a ponta, com o modelo trocado: `resposta(prompt)` é o JSON que ele devolve."""
    async def chamada(provider, *, prompt, **kw):
        card = {"resumo_ato": "x", "tipo_doc": "peticao", "relevancia_merito": "media", **resposta(prompt)}
        return SimpleNamespace(text=json.dumps(card), input_tokens=1, output_tokens=1, cached_tokens=0,
                               metadata={"model_variant": variante})

    monkeypatch.setattr(l1, "call_l1_with_vision_fallback", chamada)
    monkeypatch.setattr(l1, "create_provider", lambda p: object())
    return asyncio.run(l1.classify_mov_factsheet(
        processo={"cnj": "0", "familia": "fiscal"}, mov={"mov_id": "m", "data": "2026-11-20", "texto": ""}, classe="1B",
        documentos_anexados=[{"doc_key": "d", "titulo": "PETIÇÃO", "text_content": corpo}]))["card"]


def _card(tipo_doc="peticao", evento="nenhum", classe="1B", sem_corpo=False, card_cls=None, pedaco=False,
          **campos) -> dict:
    parsed = {"resumo_ato": "x", "tipo_doc": tipo_doc, "relevancia_merito": "alta",
              "evento_garantia": {"tipo": evento, "motivo": "valor insuficiente", "subtipo": "seguro_garantia"},
              **campos}
    return _build_card_v4(parsed, MovInput(mov_id="m", texto="x"), card_cls=card_cls, sem_corpo=sem_corpo, classe=classe,
                          pedaco=pedaco)


def _pedido(card: dict) -> dict:
    return {k: card[k] for k in CAMPOS}


class TestOSchema:
    def test_os_3_campos_nascem_vazios_no_fim_do_card(self):
        """Sob constrained decoding a ordem dos campos é a ordem da saída: no fim, os antigos saem como antes."""
        campos = MovFactSheetCardV4.model_fields
        assert tuple(campos)[-3:] == CAMPOS
        assert all(campos[c].default is None for c in CAMPOS)
        assert set(typing.get_args(typing.get_args(campos[TIPO].annotation)[0])) == {"acionar", "recusar"}

    def test_o_prompt_e_o_schema_trazem_a_mesma_regra(self):
        regra = _REGRAS_CRUS[_REGRAS_CRUS.index(f"- {TIPO}:"):]
        for texto in (regra, MovFactSheetCardV4.model_fields[TIPO].description):
            for termo in ("acionar", "recusar", "sinistro", "sucessivo", "subsidiário", "condição", "ajuste", "null"):
                assert termo in texto.lower(), termo
        assert "evento_garantia na PEÇA DE PARTE" in _REGRAS_CRUS

    def test_o_credor_nao_oferece_e_quem_da_a_garantia_a_reforca(self):
        """`reforco` é a ordem do juízo e também o endosso de quem dá a garantia. O pedido de ajuste do credor saía
        como reforço, e a concordância dele, como substituição."""
        for texto in (_REGRAS_CRUS, EventoGarantiaV4.model_fields["tipo"].description):
            regra = " ".join(texto.split())
            assert "não a oferece: a peça dele é sempre 'nenhum'" in regra
            assert "junta o endosso, o complemento ou a renovação dela ('reforco')" in regra

    def test_a_defesa_nao_e_pedido_contra_a_garantia(self):
        """O recurso do tomador contra o acionamento saía como pedido de acionar."""
        for texto in (_REGRAS_CRUS, MovFactSheetCardV4.model_fields[TIPO].description):
            regra = " ".join(texto.split())
            assert "recorre dele ou pede para SUSTÁ-LO" in regra and "não é 'acionar' nem 'recusar'" in regra


class TestOAtoNaPecaDeParte:
    @pytest.mark.parametrize("evento", ["acionamento", "recusa", "aceitacao", "levantamento"])
    @pytest.mark.parametrize("tipo_doc", ["peticao", "peticao_inicial", "recurso", "parecer"])
    def test_a_peca_de_parte_nao_traz_ato_do_juizo(self, tipo_doc, evento):
        """O status, o pivô e a relevância saem do evento: a impugnação da credora virava "recusado" e peça-pivô."""
        card = _card(tipo_doc, evento)
        assert card["evento_garantia"]["tipo"] == "nenhum"
        assert (card["status_garantia_pos_mov"], card["peca_pivo"]["e_pivo"]) == ("nenhum", False)

    def test_o_subtipo_e_o_motivo_ficam(self):
        """O portão da extração de apólice lê o `subtipo`, e a poda dele não volta."""
        eg = _card("peticao", "recusa")["evento_garantia"]
        assert eg["subtipo"] in GATEKEEPER_GARANTIA_TIPOS and eg["motivo"] == "valor insuficiente"
        assert "Com o evento 'nenhum', o `subtipo` ainda diz" in _REGRAS_CRUS
        assert "quando a PEÇA DE PARTE trata" in EventoGarantiaV4.model_fields["subtipo"].description

    @pytest.mark.parametrize("evento", ["apresentacao", "substituicao", "reforco"])
    def test_a_oferta_da_parte_fica(self, evento):
        assert _card("peticao", evento)["evento_garantia"]["tipo"] == evento

    @pytest.mark.parametrize("tipo_doc", ["decisao_interlocutoria", "despacho", "mandado", "intimacao",
                                          "recusa_aceitacao_garantia", "outros"])
    def test_a_ordem_do_juizo_continua_acionamento(self, tipo_doc):
        card = _card(tipo_doc, "acionamento")
        assert (card["evento_garantia"]["tipo"], card["peca_pivo"]["e_pivo"]) == ("acionamento", True)

    def test_a_seguradora_que_informa_o_deposito_ainda_prova_o_acionamento(self):
        """O `seguradora_paga` do classificador do L2 lê o resumo da petição dela, e o evento 'nenhum' não o apaga."""
        card = _card("peticao", "acionamento", resumo_ato="A BMG Seguros S.A. informa que depositou o valor segurado.")
        assert card["evento_garantia"]["tipo"] == "nenhum"
        assert classify_garantia_doctext([card])["garantia_acionada_tier"] == "seguradora_paga"


class TestOPedidoDaParte:
    @pytest.mark.parametrize("polo", ["ativo", "passivo", None])
    def test_o_pedido_vale_com_o_trecho_e_sem_o_polo(self, polo):
        """O Ministério Público pode pedir sem estar em polo nenhum."""
        assert _pedido(_card(**{**PEDIDO, POLO: polo})) == {**PEDIDO, POLO: polo}

    @pytest.mark.parametrize("trecho", [None, "", "-", "null"])
    def test_sem_o_trecho_nao_ha_pedido(self, trecho):
        assert _pedido(_card(**{**PEDIDO, TRECHO: trecho})) == VAZIO

    def test_o_trecho_vale_sem_a_palavra_garantia(self):
        """Uma lista de palavras apagou a recusa real de uma credora: a frase só fala da "substituição"."""
        recusa = {TIPO: "recusar", POLO: "ativo", TRECHO: "opõe-se à substituição pretendida e requer o indeferimento"}
        assert _pedido(_card(**recusa)) == recusa

    def test_sem_o_tipo_o_polo_e_o_trecho_tambem_saem(self):
        assert _pedido(_card(**{**PEDIDO, TIPO: None})) == VAZIO

    @pytest.mark.parametrize("tipo_doc", ["decisao_interlocutoria", "despacho", "sentenca", "mandado", "certidao"])
    def test_o_ato_do_juizo_que_conta_o_pedido_nao_pede(self, tipo_doc):
        assert _pedido(_card(tipo_doc, **PEDIDO)) == VAZIO

    def test_sem_corpo_e_no_ramo_da_peticao_inicial_nao_ha_pedido(self):
        """Sem corpo não há trecho. O ramo da inicial forma o conexo, e o prompt dele não traz a regra."""
        assert _pedido(_card(sem_corpo=True, **PEDIDO)) == VAZIO
        assert _pedido(_card("peticao_inicial", classe="peticao", card_cls=PeticaoExtractCardV4, **PEDIDO)) == VAZIO

    @pytest.mark.parametrize("corpo, variante, esperado", [
        (f"A exequente\n{SINISTRO.replace(' a ', chr(10) + 'a ')}. Pede deferimento.", "text", PEDIDO),
        ("A exequente conta que a apólice venceu e nada pede. " * 3, "text", VAZIO),
        ("folha de rosto, sem a peça. " * 5, l1.MODEL_VARIANT_VISION, PEDIDO)],
        ids=["no_texto", "inventado", "lido_na_imagem"])
    def test_o_trecho_que_nao_esta_no_texto_lido_nao_vale(self, monkeypatch, corpo, variante, esperado):
        """O modelo já copiou um pedido que a página não traz. O texto lido é a prova, menos na leitura por imagem."""
        assert _pedido(_le(monkeypatch, corpo, lambda prompt: PEDIDO, variante)) == esperado


_pedaco = partial(_card, pedaco=True)


class TestAPecaEmPedacos:
    def test_os_3_campos_vem_do_mesmo_pedaco_e_acionar_vence(self):
        """Fora da junção, a peça grande perderia o pedido em silêncio."""
        recusa = {TIPO: "recusar", POLO: "passivo", TRECHO: "não aceita a fiança"}
        cards = [_pedaco(**recusa), _pedaco(), _pedaco(**PEDIDO)]
        assert _pedido(_reduce_peca_and_rederive(cards)) == PEDIDO
        assert _pedido(_reduce_peca_and_rederive(cards[:2])) == recusa

    def test_o_evento_de_um_pedaco_nao_vira_ato_na_peca_de_parte(self):
        """O 2º pedaço transcreve a decisão, e o `tipo_doc` da peça vem do 1º."""
        cards = [_pedaco("peticao"), _pedaco("decisao_interlocutoria", "acionamento")]
        out = _reduce_peca_and_rederive(cards)
        assert (out["tipo_doc"], out["evento_garantia"]["tipo"], out["status_garantia_pos_mov"]) == (
            "peticao", "nenhum", "nenhum")
        assert cards[1]["evento_garantia"]["tipo"] == "acionamento"

    def test_o_pedido_num_pedaco_de_outro_rotulo_vale_na_peca(self, monkeypatch):
        """O pedaço com o pedido pode sair como anexo: quem separa o pedido do ato é o tipo da peça inteira."""
        corpo = "A exequente narra os fatos.\n" * 7_000 + SINISTRO
        assert len(corpo) > CHUNK_SIZE
        card = _le(monkeypatch, corpo, lambda prompt: {"tipo_doc": "prova_anexa", **PEDIDO}
                   if "[PARTE 2/2" in prompt else {"relevancia_merito": "alta"})
        assert (card["tipo_doc"], _pedido(card)) == ("peticao", PEDIDO)

    @pytest.mark.parametrize("tipo_doc, evento", [
        ("apolice_seguro_garantia", "nenhum"), ("decisao_interlocutoria", "nenhum"), ("acordao", "aceitacao")])
    def test_o_evento_do_pedaco_de_parte_cai_com_outro_rotulo_na_peca(self, tipo_doc, evento):
        """O anexo ou a decisão dava o rótulo da peça, e a recusa pedida no 1º pedaço virava "recusado" e peça-pivô.
        No acórdão, ela ainda escondia o evento que o juízo decidiu."""
        cards = [_pedaco("peticao", "recusa", relevancia_merito="media"), _pedaco(tipo_doc, evento)]
        out = _reduce_peca_and_rederive(cards)
        assert (out["tipo_doc"], out["evento_garantia"]["tipo"], out["peca_pivo"]["e_pivo"]) == (
            tipo_doc, evento, evento == "aceitacao")

    @pytest.mark.parametrize("ordem", [1, -1])
    def test_o_ato_do_juizo_vence_a_oferta_que_ele_relata(self, ordem):
        """O relatório conta a oferta. Com ela no 1º pedaço, o acórdão que aceitou a garantia saía como oferta."""
        cards = [_pedaco("peticao", "apresentacao", relevancia_merito="media"), _pedaco("acordao", "aceitacao")]
        out = _reduce_peca_and_rederive(cards[::ordem])
        assert (out["evento_garantia"]["tipo"], out["peca_pivo"]["e_pivo"]) == ("aceitacao", True)

    @pytest.mark.parametrize("oferta", ["apresentacao", "substituicao"])
    def test_a_oferta_vale_depois_da_decisao_transcrita(self, oferta):
        """A decisão do 1º pedaço saía do card, e a oferta do 2º ia junto."""
        cards = [_pedaco("decisao_interlocutoria", "recusa", relevancia_merito="media"),
                 _pedaco("peticao", oferta)]
        assert _reduce_peca_and_rederive(cards)["evento_garantia"]["tipo"] == oferta

    def test_o_ato_do_juizo_em_pedacos_segue_ato_e_sem_pedido(self):
        cards = [_pedaco("decisao_interlocutoria", "acionamento"),
                 _pedaco("peticao", relevancia_merito="media", **PEDIDO)]
        out = _reduce_peca_and_rederive(cards)
        assert (out["evento_garantia"]["tipo"], out["peca_pivo"]["e_pivo"], _pedido(out)) == ("acionamento", True, VAZIO)

    def test_o_subtipo_vem_do_pedaco_que_o_traz(self):
        """O portão da apólice lê o `subtipo`. Sem evento na peça, valia o do 1º pedaço, ainda que vazio."""
        sem = _pedaco("peticao", evento_garantia={"tipo": "nenhum"})
        eg = _reduce_peca_and_rederive([sem, _pedaco("peticao", "recusa")])["evento_garantia"]
        assert (eg["tipo"], eg["subtipo"]) == ("nenhum", "seguro_garantia")


def test_o_prompt_do_L2_nao_muda_com_os_3_campos():
    from src.agents.processo_synthesis.prompts import _summarize_factsheet
    from src.agents.processo_synthesis.schemas import MovFactSheetMin

    base = {"mov_id": "m1", "data": "2026-11-20", "origem": "mov", "tipo_doc": "peticao", "resumo_ato": "x",
            "decisao": {"tem_decisao": False}, "evento_garantia": {"tipo": "nenhum"}}
    assert _summarize_factsheet(MovFactSheetMin(**base, **PEDIDO)) == _summarize_factsheet(MovFactSheetMin(**base))
