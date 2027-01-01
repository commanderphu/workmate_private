"""
AI Service for document analysis with Claude
"""

from anthropic import Anthropic
import httpx
from typing import Optional
import json
import base64
from pathlib import Path
import logging

from ..core.config import settings
from . import chatgpt_service

logger = logging.getLogger(__name__)

DEFAULT_CLAUDE_MODEL = "claude-haiku-5-5"

# Neuere Modelle (z.B. Haiku 5.5) denken standardmäßig: vor dem Text kommen
# thinking-Blöcke, und das Denken zählt gegen max_tokens.
CLAUDE_MAX_TOKENS = 16000


def _response_text(response) -> str:
    """Join all text blocks of a Messages API response (thinking blocks are skipped)"""
    text = "".join(block.text for block in response.content if block.type == "text")
    if not text:
        raise ValueError(f"Claude response contains no text (stop_reason={response.stop_reason})")
    if response.stop_reason == "max_tokens":
        logger.warning("Claude response hit max_tokens, answer may be truncated")
    return text


class ClaudeService:
    """
    Service for analyzing documents with an LLM.
    LLM_PROVIDER=claude uses the Anthropic API, LLM_PROVIDER=openai any OpenAI-compatible chat API,
    LLM_PROVIDER=chatgpt the signed-in ChatGPT plan (see chatgpt_service.py).
    """

    def __init__(self):
        self.provider = (settings.LLM_PROVIDER or "claude").lower()
        if self.provider == "claude":
            if not settings.CLAUDE_API_KEY:
                raise ValueError("CLAUDE_API_KEY is not set in environment")
            self.client = Anthropic(api_key=settings.CLAUDE_API_KEY)
            self.model = settings.LLM_MODEL or DEFAULT_CLAUDE_MODEL
        elif self.provider == "openai":
            if not settings.LLM_BASE_URL or not settings.LLM_MODEL:
                raise ValueError("LLM_BASE_URL and LLM_MODEL must be set for LLM_PROVIDER=openai")
            self.client = None
            self.model = settings.LLM_MODEL
        elif self.provider == "chatgpt":
            if not settings.LLM_MODEL:
                raise ValueError("LLM_MODEL must be set for LLM_PROVIDER=chatgpt")
            self.client = None
            self.model = settings.LLM_MODEL
        else:
            raise ValueError(f"Unknown LLM_PROVIDER: {settings.LLM_PROVIDER}")

    def _complete(self, prompt: str, max_tokens: int) -> str:
        """Send a single text prompt and return the model's text answer"""
        if self.provider == "claude":
            response = self.client.messages.create(
                model=self.model,
                max_tokens=max(max_tokens, CLAUDE_MAX_TOKENS),
                messages=[{"role": "user", "content": prompt}]
            )
            return _response_text(response)

        if self.provider == "chatgpt":
            return chatgpt_service.complete(prompt, self.model)

        return self._complete_openai(prompt, self.model, max_tokens)

    def _complete_openai(self, content: str | list[dict], model: str, max_tokens: int) -> str:
        headers = {"Authorization": f"Bearer {settings.LLM_API_KEY}"} if settings.LLM_API_KEY else {}
        response = httpx.post(
            f"{settings.LLM_BASE_URL.rstrip('/')}/chat/completions",
            headers=headers,
            json={
                "model": model,
                "max_tokens": max_tokens,
                "temperature": 0.2,
                "messages": [{"role": "user", "content": content}],
            },
            timeout=120,
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"]

    def analyze_document(self, text: str, document_type: Optional[str] = None) -> dict:
        """Analyze OCR-extracted document text and return structured metadata."""
        prompt = self._build_analysis_prompt(text, document_type)
        return self._parse_ai_response(self._complete(prompt, max_tokens=2048), document_type)

    def analyze_document_image(self, image_path: Path, document_type: Optional[str] = None) -> dict:
        """Send images only to Claude or an explicitly configured vision model."""
        vision_model = (settings.LLM_VISION_MODEL or "").strip()
        if self.provider == "openai":
            if not vision_model:
                raise NotImplementedError("Set LLM_VISION_MODEL to enable image analysis")
        elif self.provider != "claude":
            raise NotImplementedError("Image analysis is unavailable for this provider")

        media_type_map = {
            ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"
        }
        suffix = image_path.suffix.lower()
        if self.provider == "openai" and suffix not in media_type_map:
            raise ValueError("Unsupported image format")
        media_type = media_type_map.get(suffix, "image/jpeg")
        image_data = base64.standard_b64encode(image_path.read_bytes()).decode("ascii")
        prompt = self._build_vision_analysis_prompt(document_type)

        if self.provider == "openai":
            content = [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{image_data}"}},
            ]
            result = self._complete_openai(content, vision_model, max_tokens=4096)
            if not isinstance(result, str):
                raise ValueError("Invalid vision response")
            metadata = self._parse_ai_response(result, document_type)
            if not isinstance(metadata, dict) or not isinstance(metadata.get("extracted_text"), str):
                raise ValueError("Invalid vision response")
            return metadata

        response = self.client.messages.create(
            model=self.model,
            max_tokens=CLAUDE_MAX_TOKENS,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": media_type, "data": image_data},
                    },
                    {"type": "text", "text": prompt}
                ],
            }],
        )
        return self._parse_ai_response(_response_text(response), document_type)

    def generate_task_suggestion(self, metadata: dict) -> Optional[dict]:
        """Generate a suggested task based on document metadata."""
        if "suggested_task" in metadata and metadata["suggested_task"]:
            return metadata["suggested_task"]

        doc_type = metadata.get("type", "document")

        # Contracts always get a task (Kündigungsfrist must not be missed)
        if doc_type != "contract" and not metadata.get("action_required", False):
            return None
        title = metadata.get("title", "Unbekanntes Dokument")
        amount = metadata.get("amount")

        if doc_type == "invoice" and amount:
            task_title = f"{title} bezahlen ({amount} {metadata.get('currency', 'EUR')})"
            task_description = f"Rechnung von {metadata.get('sender', {}).get('name', 'Unbekannt')} bezahlen"
        elif doc_type == "reminder":
            task_title = f"DRINGEND: {title} bezahlen"
            task_description = f"Mahnung! Sofort bezahlen: {amount} {metadata.get('currency', 'EUR')}"
        elif doc_type == "contract":
            partner = metadata.get("contract_partner") or metadata.get("sender", {}).get("name", "Unbekannt")
            deadline = metadata.get("cancellation_deadline") or metadata.get("due_date")
            monthly = metadata.get("monthly_cost")
            cost_hint = f" ({monthly} EUR/Monat)" if monthly else ""
            renewal_hint = " – Achtung: automatische Verlängerung!" if metadata.get("auto_renewal") else ""
            task_title = f"Kündigung prüfen: {partner}{cost_hint}"
            task_description = (
                f"Kündigungsfrist für Vertrag mit {partner} endet am {deadline}.{renewal_hint} "
                f"Kündigung rechtzeitig schriftlich einreichen."
            )
            return {
                "title": task_title,
                "description": task_description,
                "due_date": deadline,
                "priority": metadata.get("priority", "medium"),
                "amount": monthly,
            }
        elif doc_type == "identity_document":
            due_date = metadata.get("due_date")
            task_title = f"{title} verlängern / erneuern"
            task_description = f"Dokument läuft ab: {due_date}. Rechtzeitig Termin beim Bürgeramt buchen."
        else:
            task_title = f"{title} bearbeiten"
            task_description = f"Dokument '{title}' bearbeiten"

        return {
            "title": task_title,
            "description": task_description,
            "due_date": metadata.get("due_date"),
            "priority": metadata.get("priority", "medium"),
            "amount": amount,
        }

    def _parse_ai_response(self, result_text: str, document_type: Optional[str] = None) -> dict:
        try:
            if "```json" in result_text:
                json_str = result_text.split("```json")[1].split("```")[0].strip()
            elif "```" in result_text:
                json_str = result_text.split("```")[1].split("```")[0].strip()
            else:
                json_str = result_text
            return json.loads(json_str)
        except json.JSONDecodeError as e:
            return {
                "type": document_type or "other",
                "title": "Unbekanntes Dokument",
                "confidence": 0.3,
                "error": f"Failed to parse AI response: {str(e)}",
                "raw_response": result_text,
            }

    def _build_vision_analysis_prompt(self, document_type: Optional[str]) -> str:
        type_hint = f"\nHINT: This is likely a {document_type} document." if document_type else ""
        return f"""Analyze this document image and extract structured information.
{type_hint}

Return ONLY a valid JSON object with these fields:
{{
  "type": "invoice|reminder|contract|receipt|tax_document|payslip|insurance|bank_statement|letter|identity_document|other",
  "title": "Short descriptive title",
  "confidence": 0.0-1.0,
  "extracted_text": "Full OCR text from the image",
  "sender": {{"name": "...", "address": "...", "email": "...", "phone": "..."}},
  "recipient": {{"name": "...", "address": "..."}},
  "amount": number or null,
  "currency": "EUR|USD|...",
  "due_date": "YYYY-MM-DD or null",
  "issue_date": "YYYY-MM-DD or null",
  "invoice_number": "... or null",
  "iban": "... or null",
  "payment_reference": "... or null",
  "description": "Brief summary",
  "action_required": true|false,
  "priority": "low|medium|high|critical",
  "suggested_task": {{"title": "...", "description": "...", "due_date": "YYYY-MM-DD or null"}},
  "ocr_quality": "high|medium|low",
  "contract_start": "YYYY-MM-DD or null (only for contract type)",
  "contract_end": "YYYY-MM-DD or null (only for contract type)",
  "notice_period_days": number or null,
  "cancellation_deadline": "YYYY-MM-DD or null (contract_end minus notice_period)",
  "auto_renewal": true|false|null,
  "monthly_cost": number or null,
  "contract_partner": "company name or null"
}}

Type guide: invoice=Rechnung, reminder=Mahnung, contract=Vertrag, receipt=Quittung/Kassenbon,
tax_document=Steuerbescheid/Lohnsteuerbescheinigung/Steuererklärung, payslip=Gehaltsabrechnung/Lohnabrechnung,
insurance=Versicherungspolice/Schadensmeldung, bank_statement=Kontoauszug, letter=Behördenpost/Brief,
identity_document=Personalausweis/Reisepass/Führerschein/Krankenversicherungskarte (use due_date for expiry date),
other=rest.
Rules: Return ONLY JSON. Use null for missing values. Extract ALL visible text.
For identity_document: set action_required=true if expiry within 6 months, priority=high if within 3 months.
Priority: critical=Mahnung/overdue, high=due soon, medium=invoice/tax, low=receipt/statement."""

    def analyze_for_paperless(self, text: str) -> dict:
        """Analyze Paperless-ngx document: return summary + suggested tags."""
        prompt = f"""Analysiere den folgenden Dokumententext und gib strukturierte Informationen zurück.

DOKUMENTTEXT:
---
{text[:6000]}
---

Antworte NUR mit einem gültigen JSON-Objekt:
{{
  "type": "Rechnung|Mahnung|Vertrag|Quittung|Behörde|Versicherung|Bank|Sonstiges",
  "summary": "2-3 Sätze Zusammenfassung auf Deutsch: Was ist das Dokument, von wem, worum geht es?",
  "tags": ["maximal 5 Tags als kurze Strings, z.B. Absendername, Kategorie, Jahr"],
  "sender": "Firmen- oder Absendername oder null",
  "amount": Zahl oder null,
  "currency": "EUR",
  "due_date": "YYYY-MM-DD oder null",
  "action_required": true|false,
  "task_title": "Konkreter Aufgabentitel wenn action_required=true, sonst null. Beispiele: 'HU-Termin buchen: Peugeot Partner (fällig Juli 2026)', 'Dienstwagenvereinbarung unterschreiben: Matenaar', 'Rechnung bezahlen: Telekom 49,99 €', 'Mahnung begleichen: EVM bis 15.07.'"
}}

Regeln: Nur JSON. Deutsche Dokumente sind üblich. Tags sollen kurz und nützlich sein (z.B. "Telekom", "Rechnung", "2026", "Offen"). task_title soll konkret und handlungsorientiert sein — kein generisches "Dokument prüfen".
"""
        return self._parse_ai_response(self._complete(prompt, max_tokens=1024))

    def _build_analysis_prompt(self, text: str, document_type: Optional[str]) -> str:
        type_hint = f"\nHINT: This is likely a {document_type} document." if document_type else ""
        return f"""Analyze the following document text and extract structured information.
{type_hint}

DOCUMENT TEXT:
---
{text}
---

Return ONLY a valid JSON object with these fields:
{{
  "type": "invoice|reminder|contract|receipt|tax_document|payslip|insurance|bank_statement|letter|identity_document|other",
  "title": "Short descriptive title",
  "confidence": 0.0-1.0,
  "sender": {{"name": "...", "address": "..."}},
  "amount": number or null,
  "currency": "EUR|USD|...",
  "due_date": "YYYY-MM-DD or null",
  "invoice_number": "... or null",
  "description": "Brief summary",
  "action_required": true|false,
  "priority": "low|medium|high|critical",
  "suggested_task": {{"title": "...", "description": "...", "due_date": "YYYY-MM-DD or null"}},
  "contract_start": "YYYY-MM-DD or null",
  "contract_end": "YYYY-MM-DD or null",
  "notice_period_days": number or null,
  "cancellation_deadline": "YYYY-MM-DD or null",
  "auto_renewal": true|false|null,
  "monthly_cost": number or null,
  "contract_partner": "company name or null"
}}

Type guide: invoice=Rechnung, reminder=Mahnung, contract=Vertrag, receipt=Quittung,
tax_document=Steuerbescheid/Lohnsteuerbescheinigung, payslip=Gehaltsabrechnung,
insurance=Versicherung, bank_statement=Kontoauszug, letter=Behördenpost/Brief,
identity_document=Personalausweis/Reisepass/Führerschein (use due_date for expiry), other=rest.
For contract: extract Kündigungsfrist, calculate cancellation_deadline=contract_end-notice_period_days, action_required=true if cancellation_deadline within 60 days.
For identity_document: action_required=true if expiry within 6 months.
Rules: Return ONLY JSON. Use null for missing values. German documents are common."""
