import os

from app.core.config import get_settings


def test_test_suite_forces_mock_and_clears_real_model_settings():
    settings = get_settings()
    assert settings.llm_mode == "mock"
    assert settings.deepseek_api_key == ""
    assert settings.rag_service_url == ""
    assert os.environ["RAG_SERVICE_URL"] == ""
