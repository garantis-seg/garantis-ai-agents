"""O Vision só manda `thinking_budget` ao modelo que o aceita junto com PDF.

O `call_vision_l1` monta o `GenerateContentConfig` à mão. Quem diz se o modelo aceita o
`thinking_budget` com PDF é o registro (`garantis_shared.llm_models`), e não um nome
de modelo cravado aqui. O modelo que recusa responde 400 a toda chamada com PDF, e o
fallback para o texto esconde a recusa.

A falha cai no `VISION_CALL_FAIL`. A métrica de log `vision_call_fail` e o alerta dela
(`execucao-fiscal/config/alert-policies.yaml`) leem esse texto: ele é contrato.
"""
from __future__ import annotations

import asyncio
import logging

import pytest
from google.genai import types as gtypes

from garantis_shared.llm_models import aceita_thinking_budget_com_pdf, model_for
from src.agents._utils import vision as V
from src.providers.base import BaseLLMProvider

_PDF = b"%PDF-1.4 fake"
_RECUSA = model_for("peticao_leitor")
_ACEITA = model_for("peticao_confirmador")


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


def _config(model: str):
    prov = _Provider()
    asyncio.run(V.call_vision_l1(
        prov, model=model, prompt="p", pdf_bytes_list=[_PDF], thinking_budget=0))
    return prov.configs[0]


def test_premissa_o_registro_tem_os_dois_lados():
    """Sem um modelo de cada lado, os 2 testes abaixo não medem a regra."""
    assert not aceita_thinking_budget_com_pdf(_RECUSA)
    assert aceita_thinking_budget_com_pdf(_ACEITA)


def test_o_modelo_que_recusa_com_pdf_nao_recebe_thinking_config():
    assert _config(_RECUSA).thinking_config is None


def test_o_modelo_que_aceita_com_pdf_segue_sem_pensar():
    """O outro lado: o modelo que aceita continua com `thinking_budget=0`."""
    assert _config(_ACEITA).thinking_config.thinking_budget == 0


def test_a_falha_do_vision_loga_o_contrato_do_alerta_e_o_modelo(caplog):
    prov = _Provider(erro=RuntimeError("400 INVALID_ARGUMENT. Thinking budget is not supported"))

    async def _fetch(urls):
        return [_PDF]

    with pytest.MonkeyPatch.context() as mp, caplog.at_level(logging.WARNING):
        mp.setattr(V, "fetch_pdfs_from_gcs", _fetch)
        mp.setenv("VISION_L1_ENABLED", "true")
        out = asyncio.run(V.call_l1_with_vision_fallback(
            prov, model=_ACEITA, prompt="p", response_schema=None,
            gcs_urls=["gs://b/1.pdf"], gate_out={}))

    assert out == "RESPOSTA_TEXTO"
    falhas = [r.getMessage() for r in caplog.records if "VISION_CALL_FAIL" in r.getMessage()]
    assert len(falhas) == 1
    assert f"modelo={_ACEITA}" in falhas[0]
