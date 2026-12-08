"""O Vision desliga o raciocínio pelo parâmetro que o modelo aceita junto com PDF.

O `call_vision_l1` monta o `GenerateContentConfig` à mão. Quem diz qual parâmetro serve é o
registro (`garantis_shared.llm_models.pensamento_zero_com_pdf`), e não um nome de modelo
cravado aqui. O parâmetro errado dá 400 a toda chamada com PDF, e o fallback para o texto
esconde a recusa.

A falha cai no `VISION_CALL_FAIL`. A métrica de log `vision_call_fail` e o alerta dela
(`execucao-fiscal/config/alert-policies.yaml`) leem esse texto: ele é contrato.
"""
from __future__ import annotations

import asyncio
import logging

import pytest
from google.genai import types as gtypes

from garantis_shared.llm_models import model_for, pensamento_zero_com_pdf
from src.agents._utils import vision as V
from src.providers.base import BaseLLMProvider

_PDF = b"%PDF-1.4 fake"
_LEVEL = model_for("peticao_leitor")
_BUDGET = model_for("peticao_confirmador")
_NENHUM = model_for("ficha_redacao")


class _Provider:
    """`_types` REAL do SDK: o config passa pelo pydantic do google-genai."""

    def __init__(self, erro: Exception | None = None) -> None:
        self._types = gtypes
        self.configs: list = []
        outer = self

        class _Models:
            async def generate_content(self, *, model, contents, config):
                outer.configs.append(config)
                if erro is not None:
                    raise erro

                class _R:
                    text = "{}"
                    usage_metadata = None

                return _R()

        class _Aio:
            models = _Models()

        class _Client:
            aio = _Aio()

        self._client = _Client()

    def get_model_pricing(self, model):
        return {"input_per_1m": 0.0, "output_per_1m": 0.0}

    calculate_cost = BaseLLMProvider.calculate_cost

    async def agenerate(self, **kw):
        return "RESPOSTA_TEXTO"


def _pensamento(model: str):
    prov = _Provider()
    asyncio.run(V.call_vision_l1(
        prov, model=model, prompt="p", pdf_bytes_list=[_PDF], thinking_budget=0))
    return prov.configs[0].thinking_config


def test_premissa_o_registro_tem_os_tres_ramos():
    """Sem um modelo de cada ramo, os testes abaixo não medem a regra."""
    assert pensamento_zero_com_pdf(_LEVEL) == {"thinking_level": "MINIMAL"}
    assert pensamento_zero_com_pdf(_BUDGET) == {"thinking_budget": 0}
    assert pensamento_zero_com_pdf(_NENHUM) is None


def test_o_modelo_que_recusa_o_budget_com_pdf_recebe_o_level_minimal():
    pensamento = _pensamento(_LEVEL)
    assert pensamento.thinking_level == gtypes.ThinkingLevel.MINIMAL
    assert pensamento.thinking_budget is None


def test_o_modelo_que_aceita_o_budget_com_pdf_segue_com_budget_zero():
    assert _pensamento(_BUDGET).thinking_budget == 0


def test_o_modelo_que_recusa_o_parametro_nao_recebe_thinking_config():
    assert _pensamento(_NENHUM) is None


def test_a_falha_do_vision_loga_o_contrato_do_alerta_e_o_modelo(caplog):
    prov = _Provider(erro=RuntimeError("400 INVALID_ARGUMENT. Thinking budget is not supported"))

    async def _fetch(urls):
        return [_PDF]

    with pytest.MonkeyPatch.context() as mp, caplog.at_level(logging.WARNING):
        mp.setattr(V, "fetch_pdfs_from_gcs", _fetch)
        mp.setenv("VISION_L1_ENABLED", "true")
        out = asyncio.run(V.call_l1_with_vision_fallback(
            prov, model=_BUDGET, prompt="p", response_schema=None,
            gcs_urls=["gs://b/1.pdf"], gate_out={}))

    assert out == "RESPOSTA_TEXTO"
    falhas = [r.getMessage() for r in caplog.records if "VISION_CALL_FAIL" in r.getMessage()]
    assert len(falhas) == 1
    assert f"modelo={_BUDGET}" in falhas[0]
