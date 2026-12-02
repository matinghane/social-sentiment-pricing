from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_test_yml_mypy_and_eslint_do_not_swallow_failures():
    text = (ROOT / ".github/workflows/test.yml").read_text()
    assert "mypy . --ignore-missing-imports --no-error-summary || true" not in text
    assert "npx eslint . --max-warnings=0 || true" not in text
    assert "mypy . --ignore-missing-imports --no-error-summary" in text
    assert "npx eslint . --max-warnings=0" in text


def test_type_check_yml_mypy_does_not_swallow_failures():
    text = (ROOT / ".github/workflows/type-check.yml").read_text()
    assert "mypy . --ignore-missing-imports --no-error-summary || true" not in text
