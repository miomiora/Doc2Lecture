"""Gateway exports."""

from doc2lecture.gateways.llm_client import LLMGatewayProtocol, OpenAICompatClient
from doc2lecture.gateways.media_gateway import MediaServiceGateway

__all__ = [
    "LLMGatewayProtocol",
    "MediaServiceGateway",
    "OpenAICompatClient",
]
