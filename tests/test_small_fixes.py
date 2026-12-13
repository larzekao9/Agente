from nova.execution.postsale_flow import stated_reason


def test_reason_already_said_is_not_asked_again() -> None:
    for text in (
        "quiero devolver el candado porque llegó roto",
        "devolución del P-0007, no funciona",
        "quiero devolverlo, me equivoqué de medida",
    ):
        assert stated_reason(text) == text


def test_questions_and_bare_requests_have_no_reason() -> None:
    assert stated_reason("quiero devolver el candado") is None
    assert stated_reason("¿puedo devolverlo porque no me gustó?") is None
