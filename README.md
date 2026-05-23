# 📧 LangGraph Email Agent System

A sophisticated, multi-agent AI system built in **Python** using **LangGraph**, **LangChain**, and **FastAPI**. It processes incoming email streams (such as Gmail API push webhooks), analyzes their intent, generates draft replies using RAG-backed corporate context, audits policies, and exposes a Human-in-the-Loop review dashboard.

---

## 🛠️ Technology Stack

| Layer | Tools |
| :--- | :--- |
| **Agentic Framework** | LangGraph, LangChain, OpenAI API |
| **API Framework** | FastAPI, Uvicorn |
| **Vector DB** | ChromaDB (for local RAG knowledge) |
| **Database & Cache** | PostgreSQL, Redis |
| **Orchestration** | Python 3.11+, python-dotenv |

---

## 🚀 Getting Started

### Setup Environment
Create a `.env` file in the root:
\`\`\`env
OPENAI_API_KEY=your_openai_api_key
DATABASE_URL=postgresql://user:pass@localhost:5432/email_db
REDIS_URL=redis://localhost:6379
GMAIL_CLIENT_ID=your_gmail_id
GMAIL_CLIENT_SECRET=your_gmail_secret
\`\`\`

### Installation
1. Install dependencies:
   \`\`\`bash
   pip install -r email_agent_system/requirements.txt
   \`\`\`
2. Start the FastAPI webhook listener:
   \`\`\`bash
   uvicorn email_agent_system.main:app --host 0.0.0.0 --port 8000 --reload
   \`\`\`
