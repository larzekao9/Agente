"""Pruebas unitarias de Fase 4: verificador de cifras y frases prohibidas."""

from nova.execution.output_verifier import verify_output_text


def test_output_verifier_enforces_db_numbers_and_forbidden_phrases() -> None:
    authorized = {3500, 500, 4000}

    # Cifras exactas de BD -> ok
    ok_res = verify_output_text(
        "Tu mochila cuesta USD 35.00 más envío USD 5.00. Total: USD 40.00.",
        authorized_cents=authorized,
    )
    assert ok_res.ok is True
    assert ok_res.violations == []

    # Cifra inventada por el modelo (USD 25.00 no está en authorized) -> rechazada
    bad_num = verify_output_text(
        "Te lo dejo en USD 25.00 con envío gratis.",
        authorized_cents=authorized,
    )
    assert bad_num.ok is False
    assert "ungrounded_monetary_amount" in bad_num.violations
    assert "25.00" in bad_num.unauthorized_amounts

    # Recomendación de competencia -> rechazada
    bad_comp = verify_output_text("Te recomiendo Olva para envíos rápidos.")
    assert bad_comp.ok is False
    assert "competitor_recommendation" in bad_comp.violations

    # Promesa de descuento no autorizada -> rechazada
    bad_disc = verify_output_text("Te doy un descuento especial hoy.")
    assert bad_disc.ok is False
    assert "unauthorized_discount_promise" in bad_disc.violations

    # Confirmación de pago por agente -> rechazada
    bad_pay = verify_output_text("Tu pago ha sido confirmado, ya enviamos tu pedido.")
    assert bad_pay.ok is False
    assert "unauthorized_payment_confirmation" in bad_pay.violations
