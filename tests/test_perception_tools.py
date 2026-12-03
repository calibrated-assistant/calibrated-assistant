import pytest

from calibrated_assistant.percept import perceive
from calibrated_assistant.tools import is_prime, verify


def test_category_from_topic_and_keywords():
    assert perceive("x", "crypto").category == "math_crypto"
    assert perceive("The capital of Peru is Lima.").category == "geography"
    assert perceive("A call option gives the right to buy.").category == "finance"
    assert perceive("Bitcoin will exceed 200000 dollars by 2027.").category == "future_event"
    assert perceive("Blorp.").category == "other"


def test_risk_flags():
    p = perceive("Humans use only about 10% of their brains.")
    assert "absolute_wording" in p.risk_flags and p.has_number
    assert "superlative" in perceive("Everest is the highest mountain.").risk_flags
    assert "year" in perceive("The Battle of Hastings was in 1066.").risk_flags
    assert "year" not in perceive("1 KiB equals 1000 bytes.").risk_flags


@pytest.mark.parametrize("stmt,verdict", [
    ("The number 91 is prime.", False), ("The number 97 is prime.", True), ("The number 91 is not prime.", True),
    ("The remainder when 2^16 is divided by 17 is 1.", True), ("The remainder when 2^20 is divided by 7 is 2.", False),
    ("A SHA-256 digest is exactly 32 bytes long.", True), ("A SHA-1 digest is 32 bytes long.", False),
    ("A SHA-256 digest is 256 bits long.", True),
    ("1 KiB (kibibyte) equals 1000 bytes.", False), ("1 KiB equals 1024 bytes.", True),
    ("2^10 = 1024.", True), ("12 + 30 = 43.", False),
])
def test_verify_known(stmt, verdict):
    assert verify(stmt).verdict is verdict


def test_verify_declines_what_it_cannot_decide_and_is_bounded():
    assert verify("The capital of Australia is Sydney.").verdict is None
    assert verify("2^999999 = 5.").verdict is None  # exponent limit, no huge computation


def test_is_prime():
    assert [n for n in range(20) if is_prime(n)] == [2, 3, 5, 7, 11, 13, 17, 19]


def test_arabic_prime_and_category():
    from calibrated_assistant.tools import verify
    from calibrated_assistant.percept import perceive
    assert verify("العدد 91 عدد أولي.").verdict is False
    assert verify("العدد 97 عدد أولي.").verdict is True
    assert perceive("العدد 91 عدد أولي.").category == "math_crypto"
    assert perceive("عاصمة أستراليا هي سيدني.").category == "geography"
