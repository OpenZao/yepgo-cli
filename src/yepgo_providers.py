"""Standalone API routes. A provider only reads its own credential."""
from typing import NamedTuple


class Provider(NamedTuple):
    label: str
    url: str
    key_env: str


def valid_key_format(key):
    return bool(key) and key.isascii() and key.isprintable() and " " not in key


PROVIDERS = {
    "gemini": Provider("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "openai": Provider("ChatGPT (OpenAI API)", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    "claude": Provider("Claude", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
    "deepseek": Provider("DeepSeek", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    "kimi": Provider("Kimi", "https://api.moonshot.cn/v1", "MOONSHOT_API_KEY"),
    "glm": Provider("GLM", "https://open.bigmodel.cn/api/paas/v4", "ZHIPUAI_API_KEY"),
    "minimax": Provider("MiniMax", "https://api.minimax.cn/v1", "MINIMAX_API_KEY"),
    "openrouter": Provider("OpenRouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
}
