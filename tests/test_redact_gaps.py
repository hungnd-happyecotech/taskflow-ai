"""R09 (vòng 3): các dạng bí mật còn lọt qua redact()."""
import pytest

from taskflow_ai.safety import redact

CASES = [
    "client_secret=ZZ-secret-value-1",
    "id_token=ZZ-secret-value-2",
    "refresh_token=ZZ-secret-value-3",
    "access_token=ZZ-secret-value-4&x=1",
    "https://user1:ZZ-secret-value-5@host.example/path",
    '{\\"password\\": \\"ZZ-secret-value-6\\"}',
    '{"outer": "{\\"token\\": \\"ZZ-secret-value-7\\"}"}',
]


@pytest.mark.parametrize("raw", CASES)
def test_secret_values_do_not_survive_redact(raw):
    out = redact(raw)
    assert "ZZ-secret-value" not in out, out


def test_non_secret_text_is_kept():
    assert redact("Lỗi 400: tiêu đề bắt buộc (taskId=abc)") == "Lỗi 400: tiêu đề bắt buộc (taskId=abc)"
