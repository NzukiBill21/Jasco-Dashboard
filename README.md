
# Jasco Smart Support (OpenAI Edition)

This version adds an OpenAI-powered chatbot. The chatbot stores per-user chat history and sends the last few messages to OpenAI to keep context.

## Setup
1. Create and activate a virtualenv
   ```bash
   python -m venv venv && source venv/bin/activate   # windows: venv\Scripts\activate
   ```
2. Install dependencies
   ```bash
   pip install -r requirements.txt
   ```
3. Get an OpenAI API key from https://platform.openai.com (create an account if needed) and set it in your environment:
   ```bash
   export OPENAI_API_KEY="sk-..."
   export OPENAI_MODEL="gpt-3.5-turbo"  # optional
   ```
   On Windows PowerShell use `$env:OPENAI_API_KEY = "sk-..."`

4. Initialize the DB and run:
   ```bash
   flask --app app.py init-db
   flask --app app.py run
   ```

## Notes
- If OPENAI_API_KEY is not set, the chat API will return an error message (so you won't be charged unexpectedly).
- Keep the model choice conservative (gpt-3.5-turbo) while testing to reduce costs.
- We store chat history (non-sensitive) to improve context. Do not send PII to the bot.
