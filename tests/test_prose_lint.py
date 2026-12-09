"""CI gate pro prose_lint — pega regressao se alguem mexer no _build_filtro_redacao
e reintroduzir vazamento (espelha tests/test_polo_array_cleanup_sql.py). O linter
operacionaliza a List-B do <filtro_redacao_advogado>; o corpus bom/ruim e o do demo().
"""
import pytest

from src.agents.merito_synthesis.prose_lint import is_clean, lint, lint_fields, lint_tela


def test_demo_corpus():
    """O par certo/errado do filtro: errado vaza >=5 categorias, certo passa limpo."""
    from src.agents.merito_synthesis import prose_lint
    prose_lint.demo()  # asserts dentro


def test_clean_prose_passes():
    certo = ("A baixa perspectiva de exito das teses, somada a fase recursal sem "
             "decisao definitiva, sustenta um risco no minimo Medio de acionamento. "
             "A apolice foi aceita em Execucao Fiscal suspensa aguardando os Embargos.")
    assert lint(certo) == []
    assert is_clean(certo)


def test_each_listb_category_caught():
    cases = {
        "decimal_score": "o score agregado foi 0.20 no caso",
        "percentual": "chance de 40% de reversao",
        "snake_case": "conforme o campo poucas_chances do mov_id",
        "T_codigo": "aplicou-se o Template T-B1 aqui",
        "literal_bastidor": "a Matriz Daycoval determinou o risco",
        "merito_id_num": "o merito 680128 foi avaliado",
    }
    for expected_cat, txt in cases.items():
        cats = {c for c, _ in lint(txt)}
        assert cats, f"{txt!r} deveria vazar mas passou limpo"


def test_lint_fields_merges():
    viols = lint_fields("texto limpo", "score 0.5", None, "Poletto")
    cats = {c for c, _ in viols}
    assert "decimal_score" in cats
    assert "literal_bastidor" in cats


def test_empty_is_clean():
    assert lint(None) == []
    assert lint("") == []


@pytest.mark.parametrize("texto, cats", [
    ("A apólice foi aceita. O risco é Médio.", ["nivel"]),
    ("O Risco de acionamento da apólice é alto.", ["nivel"]),
    ("A garantia sustenta um risco baixo.", ["nivel"]),
    # o "risco" do processo civil nao e o nivel
    ("O juízo reconheceu o risco de dano e concedeu a tutela.", []),
    ("Não há risco ao resultado útil do processo.", []),
    ("A seguradora cobre os riscos da execução.", []),
    # a Lista B vale aqui tambem
    ("O caso tem 40% de chance.", ["percentual"]),
    (None, []),
])
def test_o_texto_da_tela_nao_fala_do_nivel(texto, cats):
    assert [c for c, _ in lint_tela(texto)] == cats
    assert "nivel" not in {c for c, _ in lint(texto)}  # so o texto da tela


@pytest.mark.parametrize("texto, trechos", [
    ("Em 12/03/2025, o juízo aceitou a apólice e suspendeu a execução fiscal.", []),
    ("Em 12/03/2025, o juizo aceitou a apolice e suspendeu a execucao fiscal.",
     ["juizo", "apolice", "execucao"]),
    ("Decisao desfavoravel em 2ª instancia, apos a sentenca de merito. Nao ha recurso.",
     ["Decisao", "desfavoravel", "instancia", "apos", "sentenca", "merito", "Nao"]),
    ("As acoes discutem o credito e os debitos tributarios.",
     ["acoes", "credito", "debitos", "tributarios"]),
    # o "ao" e o "aos" nao levam acento, e o nome da empresa vem em CAIXA ALTA do cadastro
    ("Cabe ao juízo dar vista aos autores, FALCAO CREDITO LTDA e outros.", []),
    (None, []),
])
def test_a_palavra_sem_acento_e_erro_no_texto_da_tela(texto, trechos):
    assert [t for c, t in lint_tela(texto) if c == "sem_acento"] == trechos
