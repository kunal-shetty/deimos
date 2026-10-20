# Imported lazily: config imports llm.providers before the clients can import config.
def __getattr__(name):
    if name == "LLMClient":
        from .client import LLMClient
        return LLMClient
    raise AttributeError(name)


__all__ = ["LLMClient"]
