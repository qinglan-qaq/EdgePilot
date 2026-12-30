import os

from app.core.config import get_settings


def test_test_suite_forces_mock_and_clears_real_model_settings():
    settings = get_settings()
    assert settings.llm_mode == "mock"
    assert settings.deepseek_api_key == ""
    # Settings.rag_service_url is introduced by Task 4; guard until then while
    # still proving the isolation env var is forced before app imports.
    assert os.environ["RAG_SERVICE_URL"] == ""
    assert getattr(settings, "rag_service_url", "") == ""
