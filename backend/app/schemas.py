"""Modelos Pydantic de request usados pelas rotas."""

from typing import Optional

from pydantic import BaseModel


class ChatRequest(BaseModel):
    threadId: str
    message: str
    assistantName: Optional[str] = "SMART"
    # JWT do usuário logado no Vimbo (widget com dados). Vai no corpo porque passa de 8 KB,
    # acima do limite de header do nginx.
    userToken: Optional[str] = None

class AuditorMessageRequest(BaseModel):
    message: str
    auditor_id: Optional[int] = None

class LoginRequest(BaseModel):
    login: str
    senha: str

class FAQRequest(BaseModel):
    faq_text: Optional[str] = None


class FeedbackRequest(BaseModel):
    rating: int


class SubjectRequest(BaseModel):
    subject: str


class MessageFeedbackRequest(BaseModel):
    thumb: int  # 1 ou -1
    text: Optional[str] = None


class RenameProfileRequest(BaseModel):
    old_profile: str
    new_profile: str


class DeleteProfileRequest(BaseModel):
    profile: str
    confirm: str  # precisa repetir exatamente o nome do profile


class AgentUpdateRequest(BaseModel):
    title: Optional[str] = None
    name: Optional[str] = None
    system_prompt: Optional[str] = None
    email: Optional[str] = None
    overview: Optional[str] = None
    sort_order: Optional[int] = None
    active: Optional[bool] = None
    faq_content: Optional[str] = None
    notebooklm_profile: Optional[str] = None
    hide: Optional[bool] = None
    logo_base64: Optional[str] = None


class AgentSyncPromptRequest(BaseModel):
    system_prompt: Optional[str] = None


class TTSRequest(BaseModel):
    text: str
    voice: Optional[str] = "kokoro"  # "kokoro" (default), "dora", "alex", "santa" ou "openai"
    language: Optional[str] = "pt-BR"  # "pt-BR" (default), "en-US" ou "es"


class ReceiptsRequest(BaseModel):
    delivered: list[int] = []
    read: list[int] = []


class AtendimentoHumanoRequest(BaseModel):
    cnpj: str
    email: str
    nome: Optional[str] = None
    agentName: str  # VIMBO / CONTROL → define o sistema
