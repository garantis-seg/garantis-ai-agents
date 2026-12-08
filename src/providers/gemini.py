"""
Gemini LLM Provider - Google Gemini API implementation.

Provides access to Google's Gemini models with support for
structured output via response_schema.
"""

import asyncio
import contextvars
import os
import logging
import re
import time
from typing import Any, Dict, List, Optional, Type

from garantis_shared.llm_models import cached_price_for, gemini_pricing_pairs, model_for
from garantis_shared.rate_limit import TokenBucketRateLimiter

from .base import BaseLLMProvider, LLMResponse

logger = logging.getLogger(__name__)

# Rate limiter global per-process — protege contra 503 storms quando varios
# agentes (mov_factsheet/processo_synthesis/merito_synthesis/etc)
# disparam Gemini em paralelo. Single chokepoint: todos os agentes que usam
# GeminiProvider compartilham este limiter.
#
# Sizing (Tier 3 paid):
#   - flash-lite global: 30k RPM = 500 RPS
#   - ai-agents max_instances=100 (worst case scaling)
#   - per-process: 500 / 100 = 5 RPS sustained
#   - burst 10: cobre a rajada do gather do L1
#
# Override via env GEMINI_RATE_LIMIT_RPS / GEMINI_RATE_LIMIT_BURST se preciso
# ajustar sem redeploy (e.g. degrade rapido em incident).
_GEMINI_RATE = float(os.getenv("GEMINI_RATE_LIMIT_RPS", "5.0"))
_GEMINI_BURST = int(os.getenv("GEMINI_RATE_LIMIT_BURST", "10"))
_GEMINI_ACQUIRE_TIMEOUT_S = float(os.getenv("GEMINI_RATE_LIMIT_TIMEOUT_S", "60.0"))

# ── Nova tentativa depois do 429 do Vertex ────────────────────────────────────
#: As esperas, em segundos, entre as tentativas depois de um 429 (limite de tokens por
#: minuto). A soma padrão é 210 s: cabe com folga no prazo de 1.800 s das rotas da ficha.
#: `GEMINI_429_ESPERAS_S="15,45"` troca a lista sem deploy de código. Vazio desliga.
_ESPERAS_APOS_429_S: tuple[float, ...] = tuple(
    float(x) for x in os.getenv("GEMINI_429_ESPERAS_S", "20,40,60,90").split(",") if x.strip())


def _e_limite_do_vertex(exc: BaseException) -> bool:
    """O erro é o 429 do Vertex (RESOURCE_EXHAUSTED)? Outro erro não volta ao laço."""
    return getattr(exc, "code", None) == 429 or "RESOURCE_EXHAUSTED" in str(exc)[:400]


# ── Per-call timeout do generate_content ──────────────────────────────────────
# O generate_content NAO tem timeout proprio: quando o Gemini stalla, a call
# pendura ate o teto de-facto do SDK muito depois de o engine ter desistido
# (read-timeout) e gravado timeout 0-token -> slot de worker + chamada Gemini PAGA
# desperdicados num orfao. O engine manda o header
# X-Gemini-Timeout-Ms (= seu read-timeout - buffer); o middleware ASGI poe no CV
# abaixo; agenerate capa a call nesse teto via asyncio.wait_for -> falha rapido
# (retryable no caller) e a cancelacao aborta a conexao orfa. Header ausente
# (testes/outros callers) -> backstop generoso que nao corta L3 legitimo.
gemini_call_timeout_cv: "contextvars.ContextVar[Optional[float]]" = (
    contextvars.ContextVar("gemini_call_timeout_s", default=None)
)
_GEMINI_CALL_TIMEOUT_BACKSTOP_S = float(os.getenv("GEMINI_CALL_TIMEOUT_S", "600.0"))

# ── Labels de cobranca do Vertex ──────────────────────────────────────────────
# A fatura (billing export) so agrupa gasto por label: sem eles, o gasto de Gemini
# fica sem dono (da QUANTO, nunca QUEM). `rota` = TEMPLATE da rota HTTP que
# originou a chamada, posto aqui pelo middleware (api/middleware.py) — mesmo
# mecanismo do `gemini_call_timeout_cv`. None fora de request => sem label de rota.
gemini_rota_cv: "contextvars.ContextVar[Optional[str]]" = (
    contextvars.ContextVar("gemini_rota", default=None)
)


def label_vertex(valor: str) -> str:
    """Valor aceito como label pelo Vertex: minusculas, `[a-z0-9_-]`, ate 63 chars.

    ⛔ Nao e cosmetico: label fora da regra faz o Vertex devolver 400 e a CHAMADA
    falha. Mesma regra de `garantis_shared.gemini_backend._label_vertex`.
    """
    return re.sub(r"[^a-z0-9_-]+", "_", (valor or "").lower()).strip("_")[:63]


def vertex_labels(client: Any) -> Optional[Dict[str, str]]:
    """Labels por request pro Vertex; None fora dele (o AI Studio REJEITA `labels` —
    o SDK levanta ValueError antes de mandar).

    `produtor` aqui e PONTE: o garantis-shared com o label no client
    (`make_genai_client`) poe o mesmo `produtor` em toda request, e no merge do SDK o
    do client VENCE este — mesmo valor em prod (K_SERVICE do Cloud Run).
    """
    if getattr(client, "vertexai", False) is not True:
        return None
    labels = {"produtor": label_vertex(os.getenv("K_SERVICE") or "garantis-ai-agents")}
    rota = gemini_rota_cv.get()
    if rota:
        labels["rota"] = rota
    return labels


_gemini_rate_limiter = TokenBucketRateLimiter(
    rate=_GEMINI_RATE,
    bucket_size=_GEMINI_BURST,
    name="gemini",
)

# ── TPM limiter ───────────────────────────────────────────────────────────────
# O RPS acima só conta REQUESTS; bulk-cascade de prompts grandes passa no RPS mas
# estoura o tokens/min do Gemini → trunca (l1_degraded). Este conta TOKENS. Default
# 3M tok/min/process: folga sobre o pico medido de um cascade limpo (não throttla
# 1-2 cascades); concorrência alta throttla pra ficar sob o teto do Gemini. Tune via env.
_GEMINI_TPM = float(os.getenv("GEMINI_RATE_LIMIT_TPM", "3000000"))


class _TokenRateLimiter:
    """Token bucket onde 1 token = 1 token de API (não 1 request) — cost-aware.
    ponytail: espelha garantis_shared.TokenBucketRateLimiter mas com acquire(cost)
    + reconcile pós-call; consolidar lá se ganhar um 2o caller."""

    def __init__(self, rate: float, bucket_size: float, name: str):
        self.rate = rate
        self.bucket_size = float(bucket_size)
        self.name = name
        self._tokens = float(bucket_size)
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        self._tokens = min(self.bucket_size, self._tokens + (now - self._last) * self.rate)
        self._last = now

    async def acquire(self, cost: float, timeout: float) -> None:
        cost = min(float(cost), self.bucket_size)  # anti-deadlock: nunca pede > bucket
        start = time.monotonic()
        while True:
            async with self._lock:
                self._refill()
                if self._tokens >= cost:
                    self._tokens -= cost
                    return
                wait_needed = (cost - self._tokens) / self.rate
            elapsed = time.monotonic() - start
            if elapsed >= timeout:
                logger.warning(
                    "RateLimiter '%s' TPM timeout %.1fs (cost=%.0f)",
                    self.name, elapsed, cost,
                )
                raise asyncio.TimeoutError(f"{self.name} TPM timeout {elapsed:.1f}s")
            await asyncio.sleep(min(wait_needed, timeout - elapsed, 0.25))

    def reconcile(self, estimated: float, actual: float) -> None:
        # pós-call: debita o que o estimado não cobriu (output real >> reserva).
        # Sem lock/espera — best-effort; pode deixar _tokens negativo → throttla a
        # próxima. ponytail: micro-race no float tolerável p/ rate limit.
        extra = actual - estimated
        if extra > 0:
            self._tokens = max(self._tokens - extra, -self.bucket_size)


_gemini_tpm_limiter = _TokenRateLimiter(
    rate=_GEMINI_TPM / 60.0,
    bucket_size=_GEMINI_TPM,  # ~1 min de burst
    name="gemini-tpm",
)

# Model pricing (USD per 1M tokens) — derivado do catalogo UNICO
# garantis_shared.llm_models.MODELS (fonte de verdade cross-repo). ⛔ Copia local se
# descola do catalogo em silencio, e modelo sem entry devolve 0/0 em
# get_model_pricing (engine_llm_calls grava cost_usd=0); `tests/test_pricing_fail_loud.py`
# pega a forma.

# `cached_per_1m` = preco do input servido do CACHE (10% do input onde a fatura tem
# SKU de caching; input CHEIO onde nao tem — o catalogo nunca inventa desconto).
# Sem ele, `calculate_cost` cobraria input cheio por token cacheado e o ledger
# ficaria ACIMA da fatura.
GEMINI_PRICING = {
    model: {
        "input_per_1m": inp,
        "output_per_1m": out,
        "cached_per_1m": cached_price_for(model),
    }
    for model, (inp, out) in gemini_pricing_pairs().items()
}

# So alcancado por quem nao passa modelo (test_connection, /providers): todo agent
# passa o do seu papel. Por isso nao ganha papel proprio — e o do L1, o mais barato.
DEFAULT_MODEL = model_for("engine_layer1")


# Terminações NORMAIS do Gemini. STOP = ok; MAX_TOKENS = corte legítimo de tamanho
# (caller trata/chunka). QUALQUER outra (SAFETY / RECITATION / PROHIBITED_CONTENT /
# OTHER / MALFORMED_FUNCTION_CALL...) deixa `response.text` PARCIAL → o parse
# downstream falha com 'Unterminated string'. Sem expor o finish_reason a causa
# real fica invisível e o L1 só vê 'JSONDecodeError char N'.
_GEMINI_NORMAL_FINISH = {"STOP", "FINISH_REASON_STOP", "MAX_TOKENS"}


def _usage_tokens(usage: Any) -> tuple[int, int, int]:
    """(input, output, cached) do usage_metadata do Gemini, thinking DENTRO do output.

    `thoughts_token_count` e campo SEPARADO e NAO entra em `candidates_token_count` —
    mas o vendor bilheta os dois como OUTPUT (llm_models.py: gemini-3.5-flash
    "output 9.00 incl. thinking"). Contar so candidates subnotifica o ledger, e
    muito quando a saida visivel e curta (o perfil do B1).

    Os 2 call sites (generate/agenerate) passam por aqui, nunca contam na mao —
    `tests/test_gemini_determinism.py` confere isso no texto-fonte.

    Devolve tambem `cached_content_token_count` — o caching IMPLICITO do Vertex,
    automatico e gratuito quando o PREFIXO do prompt se repete. E SUBCONJUNTO de
    prompt_token_count (nao soma, nao dobra o input), e vai pro `calculate_cost`,
    que o cobra no `cached_per_1m` (10% do input) em vez de input cheio.

    ⚠️ O cache implicito tem WARM-UP (as primeiras chamadas devolvem 0): medir com
    poucas chamadas da FALSO-NEGATIVO.

    Importa alem de custo: quase toda a nossa carga e INPUT, e cache hit alivia a
    pressao de TPM que gera 429. O numero responde a pergunta que decide o proximo
    passo: os prompts estao com a parte estatica no INICIO? (condicao do hit).
    """
    if not usage:
        return 0, 0, 0
    prompt = getattr(usage, "prompt_token_count", 0) or 0
    cached = getattr(usage, "cached_content_token_count", 0) or 0
    # LOG, nao metadata: cada agent faz cherry-pick de chaves do LLMResponse.metadata
    # (cost_usd, model_variant) — um campo novo ali seria dado MORTO, invisivel na
    # telemetria. Uma linha por chamada no unico chokepoint responde "qual e o hit
    # rate real em prod?" com 1 query no Cloud Logging, sem tocar em 8 agents nem
    # em schema. Persistir so depois de saber a magnitude.
    logger.info("GEMINI_CACHE input=%d cached=%d", prompt, cached)
    return (
        prompt,
        (getattr(usage, "candidates_token_count", 0) or 0)
        + (getattr(usage, "thoughts_token_count", 0) or 0),
        cached,
    )


def _gemini_finish_reason(response: Any) -> Optional[str]:
    """finish_reason do 1º candidate como str (enum.name) ou None — defensivo."""
    try:
        cand = (getattr(response, "candidates", None) or [None])[0]
        fr = getattr(cand, "finish_reason", None)
        return getattr(fr, "name", None) or (str(fr) if fr is not None else None)
    except Exception:
        return None


def _gemini_function_calls(response: Any) -> list[Dict[str, Any]]:
    """As chamadas de funcao do 1o candidate, como `[{name, args}]`. Defensivo:
    resposta sem parts, sem o atributo ou com SDK antigo devolve `[]`."""
    try:
        calls = getattr(response, "function_calls", None) or []
        out: list[Dict[str, Any]] = []
        for fc in calls:
            nome = getattr(fc, "name", None)
            args = getattr(fc, "args", None)
            out.append({"name": nome, "args": dict(args) if isinstance(args, dict) else args})
        return out
    except Exception:
        return []


def _gemini_text_and_finish(response: Any, model: str) -> tuple[str, Optional[str]]:
    """Extrai (text, finish_reason) e LOGA terminação anormal (prefix grepável
    GEMINI_ABNORMAL_FINISH, p/ alert policy). text='' se response.text levantar
    (resposta bloqueada / sem candidate). NÃO muda comportamento — só dá visibilidade
    da causa quando o card vem truncado."""
    finish_reason = _gemini_finish_reason(response)
    try:
        text = response.text
    except Exception as e:
        text = ""
        logger.warning(
            "GEMINI_RESPONSE_TEXT_RAISED model=%s finish_reason=%s err=%r",
            model, finish_reason, e,
        )
    if finish_reason and finish_reason not in _GEMINI_NORMAL_FINISH:
        try:
            cand = (getattr(response, "candidates", None) or [None])[0]
            safety = getattr(cand, "safety_ratings", None) if cand else None
        except Exception:
            safety = None
        logger.warning(
            "GEMINI_ABNORMAL_FINISH model=%s finish_reason=%s text_len=%d "
            "prompt_feedback=%r safety=%r — response.text vem PARCIAL (parse vai falhar)",
            model, finish_reason, len(text or ""),
            getattr(response, "prompt_feedback", None), safety,
        )
    return text, finish_reason


class GeminiProvider(BaseLLMProvider):
    """
    Google Gemini LLM provider.

    Uses the google-genai SDK for accessing Gemini models.
    Supports structured output via response_schema parameter.
    """

    def __init__(self):
        """
        Initialize Gemini provider.

        O backend e a auth (ADC no Vertex) são do `make_genai_client` do shared.
        """
        super().__init__()

        # Import here to avoid issues if not installed
        try:
            import google.genai as genai
            from google.genai import types

            self._genai = genai
            self._types = types
        except ImportError:
            raise ImportError(
                "google-genai package not installed. Install with: pip install google-genai"
            )

        # Initialize client via factory — transport httpx com TCP keepalive (sync+
        # async) pro hop ai-agents->Google nao pendurar em conexao half-open stale
        # sob burst (higiene do hop, nao cura do stall do L2; ver models/factory.py).
        from ..models.factory import create_genai_client

        self._client = create_genai_client()
        self._default_model = DEFAULT_MODEL

        logger.info(f"GeminiProvider initialized with default model: {self._default_model}")

    def _build_config_params(
        self,
        *,
        temperature: Optional[float],
        max_tokens: int,
        response_schema: Optional[Type],
        model: str,
        **kwargs,
    ) -> Dict[str, Any]:
        """Build kwargs p/ GenerateContentConfig — centralizado p/ generate/agenerate.

        Determinismo: quando temperature=0, force top_p=1.0 + top_k=1 (greedy
        strict decoding). `temperature=None` = padrão do modelo: a chamada não
        leva temperature, top_p, top_k nem seed. `thinking_budget=0` desliga o thinking mode; ausente =
        default do modelo. MEDIDO: 3.5-flash pensa por default (até em "2+2");
        3.1-flash-lite NÃO pensa por default (mas suporta, via budget>0/-1).
        """
        # Clamp único: teto da família Gemini 2.5 no Vertex é 65535 — max_output_tokens=65536 dá 400 INVALID_ARGUMENT.
        # 3.1 aceita mais, mas 65535 não muda comportamento na prática (saídas
        # reais são ordens de magnitude menores). Clampar aqui cobre todo
        # caller (generate + agenerate) sem depender de literal por-agent.
        config_params: Dict[str, Any] = {
            "max_output_tokens": min(max_tokens, 65535),
        }
        # `None` = o caller quer os parâmetros de amostragem no padrão do modelo.
        # O Google pede isso no Gemini 3: temperature baixa pode causar laço e
        # piorar o raciocínio. Por isso, com `None`, nada de amostragem sai daqui:
        # nem temperature, nem top_p/top_k, nem seed (o seed só tem efeito junto
        # da amostragem que o caller fixou).
        padrao_do_modelo = temperature is None
        if not padrao_do_modelo:
            config_params["temperature"] = temperature

        # Structured output
        if response_schema is not None:
            config_params["response_mime_type"] = "application/json"
            config_params["response_schema"] = response_schema
        elif kwargs.get("response_mime_type"):
            # Permite forcar JSON output sem passar response_schema
            # (necessario quando schema tem dict[str, Any] que Gemini Developer API rejeita)
            config_params["response_mime_type"] = kwargs["response_mime_type"]

        # System instruction (opcional). Existe pelo confirmador da peticao (C5): o
        # arnes que MEDIU aquela camada mandou a persona/as regras como
        # `system_instruction` e os candidatos como `contents`, e concatenar as duas
        # metades num `prompt` so mudaria a chamada em relacao ao que foi medido.
        # ⛔ Puramente opt-in: sem o kwarg, nada muda para os outros callers.
        if kwargs.get("system_instruction"):
            config_params["system_instruction"] = kwargs["system_instruction"]

        # Function calling nativo (opt-in). `tools` e uma lista de declaracoes
        # `{name, description, parameters}` (JSON Schema em dict) e `tool_config` e
        # `{mode, allowed_function_names}`. O caller le as chamadas em
        # `LLMResponse.metadata["function_calls"]`. Sem os 2 kwargs, nada muda.
        if kwargs.get("tools"):
            config_params["tools"] = [self._types.Tool(function_declarations=[
                self._types.FunctionDeclaration(**d) for d in kwargs["tools"]
            ])]
        if kwargs.get("tool_config"):
            tc = dict(kwargs["tool_config"])
            config_params["tool_config"] = self._types.ToolConfig(
                function_calling_config=self._types.FunctionCallingConfig(
                    mode=tc.get("mode", "AUTO"),
                    allowed_function_names=tc.get("allowed_function_names"),
                ),
            )

        # Greedy strict decoding quando temperature=0 (top_p=1, top_k=1).
        # Override possivel via kwargs.
        if padrao_do_modelo:
            pass
        elif temperature == 0.0:
            config_params["top_p"] = kwargs.get("top_p", 1.0)
            config_params["top_k"] = kwargs.get("top_k", 1)
        else:
            if "top_p" in kwargs:
                config_params["top_p"] = kwargs["top_p"]
            if "top_k" in kwargs:
                config_params["top_k"] = kwargs["top_k"]

        # Thinking mode. `thinking_budget=0` desabilita; ausente = default do modelo.
        #
        # ⛔ Sem gate por NOME de modelo: whitelist de familia FALHA ABERTA quando a
        # cascade troca de familia, e o `thinking_budget` passa a ser DESCARTADO em
        # silencio. O `try/except` logo abaixo so cobre SDK sem ThinkingConfig: o modelo
        # que recusa o parametro responde 400 do servidor. Quem sabe o que cada modelo
        # aceita e o registro `garantis_shared.llm_models` (o Vision o consulta).
        #
        # A POLITICA de usar (ou nao) thinking e do CALLER, por papel, e e MEDIDA:
        #   L1 extracao -> budget=0. A/B 15 casos curados x N=3 em gemini-3.5-flash:
        #                  43/43 campos IDENTICOS com e sem thinking, 0 instaveis —
        #                  thinking nao muda a extracao e custa 2,2x latencia e 2x $.
        #   Sintese/B1  -> SEM budget (default do modelo = pensa). A/B 86 dossies do
        #                  gold x N=3: desligar custa 4 do consenso (35->31) e cria 2
        #                  danger-under NOVOS. Guarda: teste no garantis-shared.
        thinking_budget = kwargs.get("thinking_budget")
        if thinking_budget is not None:
            try:
                config_params["thinking_config"] = self._types.ThinkingConfig(
                    thinking_budget=thinking_budget,
                )
            except (AttributeError, TypeError) as e:
                logger.warning(
                    "ThinkingConfig not supported by SDK; ignoring thinking_budget=%s: %r",
                    thinking_budget, e,
                )

        # Seed (opcional — fixa seed do sampler quando SDK suporta).
        seed = kwargs.get("seed")
        if seed is not None and not padrao_do_modelo:
            try:
                # SDK pode aceitar direto em GenerateContentConfig OR rejeitar.
                config_params["seed"] = seed
            except Exception:
                pass

        # Labels de cobranca (so Vertex) — metadado da fatura, nao muda a chamada.
        labels = vertex_labels(getattr(self, "_client", None))
        if labels:
            config_params["labels"] = labels

        return config_params

    def generate(
        self,
        prompt: str,
        model: Optional[str] = None,
        temperature: Optional[float] = 0.1,
        max_tokens: int = 16384,
        response_schema: Optional[Type] = None,
        **kwargs,
    ) -> LLMResponse:
        """
        Generate content using Gemini.

        Args:
            prompt: The text prompt.
            model: Model to use (defaults to DEFAULT_MODEL).
            temperature: Sampling temperature. `None` = padrão do modelo
                (a chamada não leva temperature, top_p, top_k nem seed).
            max_tokens: Maximum output tokens.
            response_schema: Pydantic model for structured JSON output.
            **kwargs: Additional parameters.

        Returns:
            LLMResponse with generated content.
        """
        model = model or self._default_model
        config_params = self._build_config_params(
            temperature=temperature,
            max_tokens=max_tokens,
            response_schema=response_schema,
            model=model,
            **kwargs,
        )
        config = self._types.GenerateContentConfig(**config_params)

        # Make API call
        response = self._client.models.generate_content(
            model=model,
            contents=prompt,
            config=config,
        )

        # Extract token counts
        input_tokens = 0
        output_tokens = 0
        cached_tokens = 0
        if hasattr(response, "usage_metadata") and response.usage_metadata:
            input_tokens, output_tokens, cached_tokens = _usage_tokens(response.usage_metadata)

        text, finish_reason = _gemini_text_and_finish(response, model)
        return LLMResponse(
            text=text,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cached_tokens=cached_tokens,
            raw_response=response,
            metadata={
                "provider": "gemini",
                "finish_reason": finish_reason,
                "function_calls": _gemini_function_calls(response),
                "cost_usd": self.calculate_cost(
                    model, input_tokens, output_tokens, cached_tokens
                ),
            },
        )

    async def agenerate(
        self,
        prompt: str,
        model: Optional[str] = None,
        temperature: Optional[float] = 0.1,
        max_tokens: int = 16384,
        response_schema: Optional[Type] = None,
        **kwargs,
    ) -> LLMResponse:
        """
        Async generate content using Gemini.

        Args:
            prompt: The text prompt.
            model: Model to use.
            temperature: Sampling temperature. `None` = padrão do modelo
                (a chamada não leva temperature, top_p, top_k nem seed).
            max_tokens: Maximum output tokens.
            response_schema: Pydantic model for structured JSON output.
            **kwargs: Additional parameters. Reconhecidos p/ determinismo:
                - thinking_budget (int, 0 = thinking OFF; vale pra qualquer modelo)
                - top_p (float, default 1.0 quando temperature=0)
                - top_k (int, default 1 quando temperature=0)
                - seed (int, fixa seed do sampler se SDK suporta)

        Returns:
            LLMResponse with generated content.
        """
        model = model or self._default_model
        config_params = self._build_config_params(
            temperature=temperature,
            max_tokens=max_tokens,
            response_schema=response_schema,
            model=model,
            **kwargs,
        )
        config = self._types.GenerateContentConfig(**config_params)

        # Rate limit ANTES da call — single chokepoint protege contra 503 storms.
        # asyncio.TimeoutError propagada sai como HTTP 500 da rota, que o client do
        # engine (garantis_shared/engine_v6/clients/ai_agents.py) trata como retryable.
        await _gemini_rate_limiter.acquire(timeout=_GEMINI_ACQUIRE_TIMEOUT_S)
        # TPM: input (≈4 chars/token, conhecido) + reserva output. reconcile() abaixo
        # corrige com o uso REAL pós-call (output gigante debita o excedente).
        _est_tokens = (len(prompt) if isinstance(prompt, str) else 4096) // 4 + 2048
        await _gemini_tpm_limiter.acquire(_est_tokens, timeout=_GEMINI_ACQUIRE_TIMEOUT_S)

        # Make async API call — BOUNDED: sem isto o generate_content pendura
        # ate o teto do SDK (~230-250s) quando o Gemini stalla. O CV vem do header
        # X-Gemini-Timeout-Ms (engine read-timeout - buffer); ausente -> backstop.
        # wait_for cancela a coroutine no estouro -> aborta a chamada orfa.
        _call_timeout_s = gemini_call_timeout_cv.get() or _GEMINI_CALL_TIMEOUT_BACKSTOP_S
        # 18/11/2026 (loop de fichas, rodada 8): com a fila de fichas a 24, o Vertex devolveu
        # "429 RESOURCE_EXHAUSTED. TPM quota exhausted" ao redator, e 4 fichas de 82 morreram
        # no `redigir_v4_step`, porque ninguém tentava de novo. O Google pede espera crescente
        # depois do 429. A espera só vale na chamada SEM o header de timeout do engine: a rota
        # com header tem prazo curto, e o caller dela já tenta de novo.
        esperas = _ESPERAS_APOS_429_S if gemini_call_timeout_cv.get() is None else ()
        try:
            for tentativa in range(len(esperas) + 1):
                try:
                    response = await asyncio.wait_for(
                        self._client.aio.models.generate_content(
                            model=model,
                            contents=prompt,
                            config=config,
                        ),
                        timeout=_call_timeout_s,
                    )
                    break
                except Exception as exc:  # noqa: BLE001 — só o 429 volta ao laço
                    if not _e_limite_do_vertex(exc) or tentativa >= len(esperas):
                        raise
                    logger.warning(
                        "GEMINI_429_NOVA_TENTATIVA model=%s rota=%s tentativa=%d espera=%.0fs",
                        model, gemini_rota_cv.get(), tentativa + 1, esperas[tentativa])
                    await asyncio.sleep(esperas[tentativa])
        except asyncio.TimeoutError:
            logger.warning(
                "GEMINI_CALL_TIMEOUT model=%s timeout=%.0fs prompt_chars=%d — "
                "abortado (retryable no caller)",
                model, _call_timeout_s,
                len(prompt) if isinstance(prompt, str) else -1,
            )
            raise

        # Extract token counts
        input_tokens = 0
        output_tokens = 0
        cached_tokens = 0
        if hasattr(response, "usage_metadata") and response.usage_metadata:
            input_tokens, output_tokens, cached_tokens = _usage_tokens(response.usage_metadata)

        # Reconcilia o TPM com o uso real (estimativa cobriu input+reserva; output
        # real pode estourar a reserva — debita a diferença, throttla a próxima).
        _gemini_tpm_limiter.reconcile(_est_tokens, (input_tokens or 0) + (output_tokens or 0))

        text, finish_reason = _gemini_text_and_finish(response, model)
        return LLMResponse(
            text=text,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cached_tokens=cached_tokens,
            raw_response=response,
            metadata={
                "provider": "gemini",
                "finish_reason": finish_reason,
                "function_calls": _gemini_function_calls(response),
                "cost_usd": self.calculate_cost(
                    model, input_tokens, output_tokens, cached_tokens
                ),
            },
        )

    def test_connection(self) -> bool:
        """Test Gemini API connection."""
        try:
            response = self.generate(
                prompt="Responda apenas 'OK'.",
                model=self._default_model,
                max_tokens=10,
            )
            return bool(response.text and "OK" in response.text.upper())
        except Exception as e:
            logger.error(f"Gemini connection test failed: {e}")
            return False

    def get_available_models(self) -> List[str]:
        """Get list of available Gemini models."""
        return list(GEMINI_PRICING.keys())

    def get_default_model(self) -> str:
        """Get default model."""
        return self._default_model

    def get_model_pricing(self, model: str) -> Dict[str, float]:
        """Get pricing for a Gemini model.

        Modelo fora do catalogo devolve 0/0 — e GRITA. O retorno silencioso e o
        mecanismo que esconde gasto (tokens gravados com cost_usd=0, fora do ledger),
        e ele reincide a cada modelo novo que entra sem entry no catalogo. Prefixo
        estruturado (`GEMINI_PRICING_MODEL_UNKNOWN`) pra alert policy.
        """
        pricing = GEMINI_PRICING.get(model)
        if pricing is None:
            logger.error(
                "GEMINI_PRICING_MODEL_UNKNOWN model=%s — cost_usd sai 0; "
                "adicione o modelo em garantis_shared.llm_models.MODELS "
                "(preco da FATURA, nao da doc)", model,
            )
            return {"input_per_1m": 0.0, "output_per_1m": 0.0}
        return pricing

    def supports_structured_output(self) -> bool:
        """Gemini supports structured output via response_schema."""
        return True

    def set_default_model(self, model: str) -> None:
        """
        Set the default model.

        Args:
            model: Model name to use as default.
        """
        if model in GEMINI_PRICING:
            self._default_model = model
            logger.info(f"Default Gemini model set to: {model}")
        else:
            logger.warning(f"Unknown model {model}, keeping current default: {self._default_model}")
