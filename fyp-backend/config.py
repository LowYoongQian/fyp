import logging
import os

from dotenv import load_dotenv


load_dotenv()

logger = logging.getLogger(__name__)

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_CHAT_MODEL = os.getenv(
    "OPENROUTER_CHAT_MODEL", "anthropic/claude-haiku-5.5"
).strip()
# The assistant makes at most one planner call per question: no fallback model, no retry, no embeddings (BR-09).
AI_LLM_TIMEOUT_SECONDS = float(os.getenv("AI_LLM_TIMEOUT_SECONDS", "20"))
# Planner-call budgets. The account limits are shared by every lecturer and should sit below the OpenRouter
# account's own quota; questions answered by the built-in rules never use them.
AI_LLM_ACCOUNT_PER_MINUTE = int(os.getenv("AI_LLM_ACCOUNT_PER_MINUTE", "15"))
AI_LLM_ACCOUNT_PER_DAY = int(os.getenv("AI_LLM_ACCOUNT_PER_DAY", "45"))
AI_LLM_USER_PER_MINUTE = int(os.getenv("AI_LLM_USER_PER_MINUTE", "5"))
AI_LLM_USER_PER_DAY = int(os.getenv("AI_LLM_USER_PER_DAY", "20"))
AI_QUESTIONS_PER_MINUTE = int(os.getenv("AI_QUESTIONS_PER_MINUTE", "20"))

if not OPENROUTER_API_KEY:
    logger.error("OPENROUTER_API_KEY is not configured. AI Assistant requests are disabled.")
