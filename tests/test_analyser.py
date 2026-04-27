"""Tests for static analysis / runtime compatibility detection."""

from pathlib import Path
import pytest

from benchmarker.analyser import analyse, SUPPORTED_RUNTIMES

FIXTURES = Path(__file__).parent / "fixtures"


class TestSampleHandler:
    def setup_method(self):
        self.result = analyse(FIXTURES / "sample_handler.py")

    def test_all_runtimes_compatible(self):
        assert self.result.compatible_runtimes == SUPPORTED_RUNTIMES

    def test_no_third_party_imports(self):
        assert self.result.third_party_imports == []

    def test_handler_found(self):
        assert self.result.handler_found is True

    def test_no_exclusions(self):
        assert self.result.excluded_runtimes == {}


class TestMatchHandler:
    def setup_method(self):
        self.result = analyse(FIXTURES / "match_handler.py")

    def test_python39_excluded(self):
        assert "python3.9" in self.result.excluded_runtimes

    def test_python310_compatible(self):
        assert "python3.10" in self.result.compatible_runtimes

    def test_python311_compatible(self):
        assert "python3.11" in self.result.compatible_runtimes

    def test_python312_compatible(self):
        assert "python3.12" in self.result.compatible_runtimes

    def test_handler_found(self):
        assert self.result.handler_found is True


class TestThirdPartyHandler:
    def setup_method(self):
        self.result = analyse(FIXTURES / "third_party_handler.py")

    def test_third_party_detected(self):
        assert "requests" in self.result.third_party_imports

    def test_warning_about_third_party(self):
        assert any("third-party" in w.lower() for w in self.result.warnings)

    def test_all_runtimes_still_compatible(self):
        # Third-party imports don't exclude runtimes — they just warn
        assert self.result.compatible_runtimes == SUPPORTED_RUNTIMES


class TestNoHandler:
    def test_no_handler_warning(self, tmp_path):
        src = tmp_path / "no_handler.py"
        src.write_text("x = 1\n")
        result = analyse(src)
        assert result.handler_found is False
        assert any("handler" in w.lower() for w in result.warnings)


class TestSyntaxError:
    def test_raises_on_invalid_syntax(self, tmp_path):
        src = tmp_path / "bad.py"
        src.write_text("def (:\n")
        with pytest.raises(ValueError, match="Cannot parse"):
            analyse(src)


class TestWalrusOperator:
    def test_walrus_does_not_exclude_supported_runtimes(self, tmp_path):
        src = tmp_path / "walrus.py"
        src.write_text(
            "def handler(event, context):\n"
            "    if (n := event.get('n', 0)) > 0:\n"
            "        return n\n"
        )
        result = analyse(src)
        # Walrus is 3.8+ — all our supported runtimes (3.9+) are fine
        assert result.compatible_runtimes == SUPPORTED_RUNTIMES
