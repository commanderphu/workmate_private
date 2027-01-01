"""Opt-in image analysis. All requests stay in process."""

import base64
from unittest.mock import Mock

import httpx
import pytest

from app.services import claude_service
from app.services.claude_service import ClaudeService


@pytest.fixture
def vision(monkeypatch):
    config = claude_service.settings
    monkeypatch.setattr(config, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(config, "LLM_BASE_URL", "https://example.org/proxy/v1/")
    monkeypatch.setattr(config, "LLM_API_KEY", None)
    monkeypatch.setattr(config, "LLM_MODEL", "text")
    monkeypatch.setattr(config, "LLM_VISION_MODEL", "vision")
    response = httpx.Response(
        200,
        request=httpx.Request("POST", "https://example.org"),
        json={"choices": [{"message": {"content": '{"extracted_text":"Grüße"}'}}]},
    )
    send = Mock(return_value=response)
    monkeypatch.setattr(claude_service.httpx, "post", send)
    return send


@pytest.mark.parametrize(
    "suffix, mime",
    [(".PNG", "image/png"), (".jpg", "image/jpeg"), (".jpeg", "image/jpeg")],
)
def test_vision_request(vision, tmp_path, suffix, mime):
    scan = tmp_path / ("scan" + suffix)
    scan.write_bytes(bytes(range(256)))
    service = ClaudeService()
    assert service.analyze_document_image(scan, "invoice") == {
        "extracted_text": "Grüße"
    }
    vision.assert_called_once()
    assert vision.call_args.args == ("https://example.org/proxy/v1/chat/completions",)
    assert vision.call_args.kwargs["headers"] == {}
    request = vision.call_args.kwargs["json"]
    assert request["model"] == "vision"
    (message,) = request["messages"]
    assert message["role"] == "user"
    text, image = message["content"]
    assert text == {
        "type": "text",
        "text": service._build_vision_analysis_prompt("invoice"),
    }
    assert image["type"] == "image_url"
    prefix, encoded = image["image_url"]["url"].split(",", 1)
    assert prefix == f"data:{mime};base64"
    assert base64.b64decode(encoded, validate=True) == scan.read_bytes()
    service.analyze_document("Text")
    assert vision.call_args.kwargs["json"]["model"] == "text"
    assert isinstance(vision.call_args.kwargs["json"]["messages"][0]["content"], str)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_no_implicit_upload(vision, tmp_path, monkeypatch, value):
    monkeypatch.setattr(claude_service.settings, "LLM_VISION_MODEL", value)
    with pytest.raises(NotImplementedError):
        ClaudeService().analyze_document_image(tmp_path / "missing.png")
    vision.assert_not_called()


def test_chatgpt_remains_text_only(vision, tmp_path, monkeypatch):
    monkeypatch.setattr(claude_service.settings, "LLM_PROVIDER", "chatgpt")
    with pytest.raises(NotImplementedError):
        ClaudeService().analyze_document_image(tmp_path / "missing.png")
    vision.assert_not_called()


def test_reject_other_formats(vision, tmp_path):
    with pytest.raises(ValueError):
        ClaudeService().analyze_document_image(tmp_path / "document.pdf")
    vision.assert_not_called()


def test_no_second_call_on_rate_limit(vision, tmp_path, monkeypatch):
    monkeypatch.setattr(claude_service.settings, "LLM_API_KEY", "test")
    scan = tmp_path / "scan.png"
    scan.write_bytes(b"fixture")
    vision.return_value = httpx.Response(
        429, request=httpx.Request("POST", "https://example.org")
    )
    with pytest.raises(httpx.HTTPStatusError):
        ClaudeService().analyze_document_image(scan)
    vision.assert_called_once()
    assert vision.call_args.kwargs["headers"] == {"Authorization": "Bearer test"}


@pytest.mark.parametrize(
    "content", ["invalid", "[]", "{}", '{"extracted_text": null}', ""]
)
def test_invalid_ocr_is_not_a_successful_scan(vision, tmp_path, content):
    scan = tmp_path / "scan.png"
    scan.write_bytes(b"fixture")
    vision.return_value = httpx.Response(
        200,
        request=httpx.Request("POST", "https://example.org"),
        json={"choices": [{"message": {"content": content}}]},
    )
    with pytest.raises(ValueError, match="vision response"):
        ClaudeService().analyze_document_image(scan)
    vision.assert_called_once()


def test_claude_keeps_native_image_format(vision, tmp_path, monkeypatch):
    monkeypatch.setattr(claude_service.settings, "LLM_PROVIDER", "claude")
    monkeypatch.setattr(claude_service.settings, "CLAUDE_API_KEY", "test")
    client = Mock()
    client.messages.create.return_value = Mock(
        stop_reason="end_turn", content=[Mock(type="text", text='{"title":"OK"}')]
    )
    monkeypatch.setattr(claude_service, "Anthropic", Mock(return_value=client))
    scan = tmp_path / "scan.png"
    scan.write_bytes(b"fixture")
    assert ClaudeService().analyze_document_image(scan) == {"title": "OK"}
    vision.assert_not_called()
    request = client.messages.create.call_args.kwargs
    assert request["model"] == "text"
    image, prompt = request["messages"][0]["content"]
    assert image["source"]["media_type"] == "image/png"
    assert base64.b64decode(image["source"]["data"]) == b"fixture"
    assert prompt["type"] == "text"
