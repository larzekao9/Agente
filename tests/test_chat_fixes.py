"""Fallos vistos en el simulador: listas numeradas y montos en texto."""

from nova.execution.choices import expand_numbers
from nova.execution.output_verifier import extract_monetary_amounts, numbers_in

LISTED = "1. Llave de paso (PL-001): Bs 38.00\n2. Codo PVC (PL-002): Bs 3.00"
PAGE = "1. Bisagra (BI-001): Bs 15.00\n(Te muestro 10 de 20: del 1 al 10. Escribe «más».)"


def test_a_list_number_sent_with_another_question() -> None:
    assert expand_numbers("1\nq caracteristicas tiene?", LISTED) == (
        "Llave de paso\nq caracteristicas tiene?"
    )


def test_a_range_is_not_read_as_list_numbers() -> None:
    assert expand_numbers("quierio del 1 al 10", PAGE) == "quierio del 1 al 10"


def test_aguarras_no_es_un_precio_en_soles() -> None:
    listado = "Diluir con aguarrás.\n3. Rodillo de lana: Bs 45.00"
    assert extract_monetary_amounts(listado) == ["45.00"]
    assert extract_monetary_amounts("cuesta S. 30 o $ 5") == ["30.00", "5.00"]


def test_se_puede_repetir_lo_que_dijo_el_cliente() -> None:
    assert 500.0 in numbers_in("user: mi presupuesto es de 500 bolivianos\ncuanto dije?")
    assert numbers_in("tubo de 3/4 y 2,5 metros") >= {2.5}
