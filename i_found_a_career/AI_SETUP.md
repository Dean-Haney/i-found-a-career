# Using an AI assistant

## Copy and paste (the default, no setup)

1. On a job, choose **Apply**, then build the application package.
2. Press **Copy prompt** and paste it into the assistant you already use: ChatGPT, Claude, Gemini, Grok or another.
3. Paste the JSON answer back into the app. It checks the answer against your approved facts before creating any document.

If one assistant reaches its usage limit, the same prompt works in another. A free tier may be enough; limits are set by the
provider. Assistants differ, so an answer can be rejected: read the reason shown and ask the assistant to fix it. Read every draft
before you use it.

The prompt contains your approved work history and preferences. It goes to the company whose assistant you paste it into.

## Local models (optional)

With [Ollama](https://ollama.com) the app can draft on your own computer, so nothing is sent to an AI company. It needs a capable
computer. Only two models are supported: `qwen3.5:4b` (writes) and `llama3.1:8b` (checks). See
[BUILDER_SETUP.md](BUILDER_SETUP.md); an example is in `config/examples/model_access.direct.example.json`.

## Paid API access

Not used. The app holds no API key and cannot spend money.
